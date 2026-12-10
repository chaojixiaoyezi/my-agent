"""联测监控停轮、原清理墓碑、工作流身份和真实调度会话路由。"""
import json
import time

import pytest

from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.scheduler.dispatch import _AttentionWake, _retry_cancellations
from agent_py_agent.agent.scheduler.monitor_attention import (
    CANCEL_UNCONFIRMED_CODE,
    apply_attention,
    queue_wake_read_decision,
    round_workflow_run_id,
)
from agent_py_agent.tests.test_scheduler_attention_routes import _pending
from agent_py_agent.tests.test_scheduler_stall_watchdog import (
    OWNERS,
    _case,
    _child,
    _dead_pid,
    _legacy_cancelled,
    _round,
    _terminal,
)
from agent_py_agent.tests.test_scheduler_str3_review import (
    _attention_wakes,
    _notice_job,
    _runtime_only_feishu_channels,
)


def _runtime(agent, channels):
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=channels)
    return BackgroundMainAgentScheduler({'runtime': runtime, 'store': agent.conversation_store,
                                         'scheduler_service': agent.scheduler_service})


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('incident', ['cancel', 'stall', 'wake'])
def test_one_notice_owner_across_restart_scan_and_watchdog(tmp_path, owner, incident):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention

    agent, repo, job = _case(tmp_path, owner)
    now = time.time()
    if incident == 'stall':
        _pending(repo, job, now)
    elif incident == 'wake':
        repo.update_job_attention(job['job_id'], lambda current: queue_wake_read_decision(
            current, {'run_id': 'srun_unreadable'}, now), now=now)
    else:
        row = {'status': 'unknown', 'error_code': CANCEL_UNCONFIRMED_CODE, 'trigger': 'due', 'run_id': 'srun_stop'}
        repo.update_job_attention(job['job_id'], lambda current: apply_attention(current, row, now=now), now=now)
    runtime = _runtime(agent, agent.delivery_service)
    _AttentionWake(job['job_id']).publish(agent.scheduler_service)
    wakes = _attention_wakes(agent.conversation_store)
    assert len(wakes) == int(incident == 'cancel')
    agent.scheduler_service.round_supervision._flush(now)
    assert len(agent.delivery_service.sent) == int(incident != 'cancel')
    for signal in wakes:
        runtime.tick_thread(signal.thread_id, now=now)
    flush_attention(agent, job['job_id'])
    agent.scheduler_service.round_supervision._flush(now+1)
    assert len(agent.delivery_service.sent) == 1
    text = agent.delivery_service.sent[0]
    assert {'stall': '补跑一次', 'cancel': '已发生', 'wake': '无法读取唤醒记录'}[incident] in text and '/schedule' not in text
    if incident == 'wake':
        assert '系统会继续检查' in text and '已停止这一轮' not in text
    assert repo.get_job(job['job_id'])['attention']['notices'] == []


@pytest.mark.parametrize('owner', OWNERS)
def test_unreadable_wake_keeps_transport_identity_beside_a_stall(tmp_path, owner, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    now = time.time()
    updated = repo.update_job_attention(job['job_id'], lambda current: queue_wake_read_decision(
        current, {'run_id': 'srun_unreadable'}, now), now=now)
    wake, = updated['attention']['notices']
    _pending(repo, job, now + 1)
    keys = []
    deliver = agent.delivery_service.deliver

    def record(context, envelope):
        keys.append(context.idempotency_key)
        return deliver(context, envelope)

    monkeypatch.setattr(agent.delivery_service, 'deliver', record)
    for step in (1, 2, 3):
        agent.scheduler_service.round_supervision._flush(now + step)
    assert len(keys) == 2
    assert keys[0] == f"monitor-attention:{job['job_id']}:{wake['notice_id']}"
    assert keys[1] != keys[0]
    warning, decision = agent.delivery_service.sent
    assert '仍在工作' in warning and '已停止这一轮' not in warning
    assert '补跑一次' in decision and '无法读取唤醒记录' not in decision
    assert repo.get_job(job['job_id'])['attention']['notices'] == []


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('manual', [False, True])
def test_released_round_retains_unconfirmed_cleanup_for_str(tmp_path, owner, manual, monkeypatch):
    from agent_py_agent.agent.scheduler.tool import ScheduleTool

    agent, repo, job, old = _round(tmp_path, owner)
    _legacy_cancelled(agent, _child(agent, old), pid=_dead_pid(), fresh_session_id=False)
    if manual:
        tool = ScheduleTool(agent)
        stopped = tool.execute({'action': 'cancel', 'job_id': job['job_id'], 'expected_version': repo.get_job(job['job_id'])['version']})
        assert stopped.ok, stopped.output
        started = tool.execute({'action': 'run_now', 'job_id': job['job_id']})
        assert started.ok, started.output
        successor = json.loads(started.output)['run']
        assert successor['run_id'] != old['run_id']
    else:
        supervisor = agent.scheduler_service.round_supervision
        now = old['watchdog']['check_at']
        supervisor._check(old, now)
        supervisor._check(repo.get_active_run(old['run_id']), now + 305)
    archived = _terminal(repo, old)
    assert archived['status'] == 'unknown' and archived['reexecutable'] is False
    assert archived['cancel_cleanup_confirmed'] is False
    assert old['run_id'] in repo.get_job(job['job_id'])['cancel_pending_run_ids']
    recovered = []
    handler = agent.scheduler_service.cancellation_handler
    def retry(run):
        recovered.append(run['run_id'])
        return handler(run)
    monkeypatch.setattr(agent.scheduler_service, 'cancellation_handler', retry)
    _retry_cancellations(agent.scheduler_service)
    assert recovered == [old['run_id']]
    assert _terminal(repo, old) == archived
    assert not any(run.get('makeup_for') == old['run_id'] for run in repo._store_snapshot()['runs'].values())


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('transient', [False, True])
def test_decision_worker_uses_verified_fallback_and_runtime_adapter(tmp_path, owner, transient, monkeypatch):
    agent, repo, existing_job = _case(tmp_path, owner)
    job, destination = _notice_job(agent, repo, existing_job, route='fallback-work')
    channels, sent = _runtime_only_feishu_channels(agent, monkeypatch)
    worker = _runtime(agent, channels)
    now = time.time()
    _pending(repo, job, now)
    def sweep(when):
        for _ in range(8):
            worker._enqueue_scheduler_runs(now=when, deadline=time.monotonic()+1)
            future = agent.scheduler_service.round_supervision.future
            if future is not None:
                future.result(timeout=10)
    if transient:
        threads = agent.conversation_store.threads
        original = threads.load_report
        with monkeypatch.context() as fault:
            def unavailable(thread_id):
                if thread_id == job['thread_id']:
                    return None, {'error_type': 'OSError', 'category': 'io'}
                return original(thread_id)
            fault.setattr(threads, 'load_report', unavailable)
            sweep(now)
            pending, = repo.get_job(job['job_id'])['attention']['notices']
            assert pending['attempts'] == 0 and pending['status'] == 'pending' and not sent
            now = max(now+1, pending.get('retry_at', 0))
    sweep(now+1)
    sweep(now+2)
    assert len(sent) == 1, repo.get_job(job['job_id'])['attention']['notices']
    target, key = sent[0]
    assert target == destination.channel_bindings[0].channel_user_id and key
    assert repo.get_job(job['job_id'])['attention']['notices'] == []


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('shape', ['prior_pause', 'newer_done', 'independent_pause'])
def test_receipt_workflows_and_retry_pins_select_authoritative_heads(tmp_path, owner, shape):
    from agent_py_agent.agent.local_storage.tool_operations import (
        ToolOperationClaimRequest,
        ToolOperationCompletionRequest,
        new_tool_operation_holder,
    )
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
    from agent_py_agent.agent.tooling.tool_operation_coordinator import _result_payload
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, _, _, run = _round(tmp_path, owner)
    run = {**run, 'claim_epoch': 3}
    run_id = run['run_id']
    first, second = (round_workflow_run_id(run_id, epoch) for epoch in (1, 2))
    heads = {first: 'paused_for_resume'}
    receipts = []
    if shape != 'prior_pause':
        heads[second] = 'succeeded'
        receipts.append(first)
    if shape == 'independent_pause':
        heads['independent-receipt'] = 'waiting_for_agent'
        receipts.append('independent-receipt')
    store = WorkflowRunStore(agent.home_paths.owner_home_dir)
    for key, state in heads.items():
        folder = store.run_dir(key)
        folder.mkdir(parents=True)
        (folder / 'run.json').write_text(json.dumps({'workflow_run_id': key, 'status': state}))
    for key in receipts:
        record = agent.local_store.claim_tool_operation(ToolOperationClaimRequest(owner_id=agent.home_paths.owner_id,
            run_id=run_id, task_id=run_id, operation_id=key, tool='workflows', args_hash='synthetic',
            idempotency_key=key, idempotency_scope='operation', idempotency_namespace='workflow-composition',
            holder=new_tool_operation_holder(), lease_expires_at=time.time()+60)).record
        agent.local_store.finish_tool_operation(ToolOperationCompletionRequest(owner_id=agent.home_paths.owner_id,
            run_id=run_id, operation_id=key, holder_id=record.holder_id, generation=record.generation, status='succeeded',
            result=_result_payload(ToolHandlerOutcome(tool='workflows', ok=True, output='',
                result_envelope={'workflow_run_id': key}), redacted_input={'action': 'run'})))
    facts = agent.scheduler_service.round_supervision.observe(run)
    assert facts.wait == (shape != 'newer_done')
    assert (first if shape == 'prior_pause' else second) in facts.cursor
    if shape != 'prior_pause':
        assert first not in facts.cursor
    if shape == 'independent_pause':
        assert 'independent-receipt' in facts.cursor


@pytest.mark.parametrize('owner', OWNERS)
def test_retry_checks_old_structured_workflow_hint_only_without_existing_pin(tmp_path, owner):
    from agent_py_agent.agent.conversation.task_resources import round_workflow_head
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, _, _, run = _round(tmp_path, owner)
    workflows = WorkflowRunStore(agent.home_paths.owner_home_dir)
    old = 'legacy-workflow-receipt'
    run.update(claim_epoch=3, tool={'name': 'workflows', 'arguments': {'action': 'run', 'workflow_id': 'example'}},
               structured_result={'workflow_run_id': old})
    folder = workflows.run_dir(old)
    folder.mkdir(parents=True)
    (folder / 'run.json').write_text(json.dumps({'workflow_run_id': old, 'workflow_id': 'example',
                                                 'status': 'paused_for_resume'}))
    waiting, cursor = round_workflow_head(agent, run)
    assert waiting and old in cursor
    newest = round_workflow_run_id(run['run_id'], 2)
    folder = workflows.run_dir(newest)
    folder.mkdir()
    (folder / 'run.json').write_text(json.dumps({'workflow_run_id': newest, 'workflow_id': 'example',
                                                 'status': 'succeeded'}))
    waiting, cursor = round_workflow_head(agent, run)
    assert not waiting and newest in cursor and old not in cursor


@pytest.mark.parametrize('owner', OWNERS)
def test_retry_pin_scan_resumes_and_rechecks_newer_publication(tmp_path, owner):
    from agent_py_agent.agent.conversation.task_resources import (
        EVIDENCE_LIMIT_COUNT,
        PartialEvidence,
        round_workflow_head,
    )
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, _, _, run = _round(tmp_path, owner)
    epoch = EVIDENCE_LIMIT_COUNT + 2
    run['claim_epoch'] = epoch
    workflows = WorkflowRunStore(agent.home_paths.owner_home_dir)
    def publish(number, state):
        key = round_workflow_run_id(run['run_id'], number)
        folder = workflows.run_dir(key)
        folder.mkdir(parents=True)
        (folder / 'run.json').write_text(json.dumps({'workflow_run_id': key, 'status': state}))
        return key

    oldest = publish(1, 'paused_for_resume')
    with pytest.raises(PartialEvidence) as pending:
        round_workflow_head(agent, run)
    run['watchdog']['workflow_pin_scan'] = json.loads(json.dumps(pending.value.cursor))
    waiting, cursor = round_workflow_head(agent, run)
    assert waiting and oldest in cursor
    newest = publish(epoch, 'succeeded')
    waiting, cursor = round_workflow_head(agent, run)
    assert not waiting and newest in cursor and oldest not in cursor


@pytest.mark.parametrize('owner', OWNERS)
def test_transient_execution_origin_recheck_preserves_decision_budget(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.execution_threads import ensure_execution_thread
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    agent, repo, existing = _case(tmp_path, owner)
    source = existing.get('source_thread_id') or existing['thread_id']
    thread = ensure_execution_thread(agent, source, 'route-recheck', kind='scheduled')
    job, _ = repo.create_job(SchedulerJobCreateRequest(name='合成复核', prompt='检查', thread_id=thread.thread_id,
        source_thread_id=source, creator=existing['creator'], schedule=existing['schedule']))
    now = time.time()
    _pending(repo, job, now)
    threads = agent.conversation_store.threads
    reads = []
    load_report = threads.load_report
    with monkeypatch.context() as fault:
        def unstable(key):
            if key == source:
                reads.append(key)
                if len(reads) == 2:
                    return None, {'error_type': 'OSError', 'category': 'io'}
            return load_report(key)
        fault.setattr(threads, 'load_report', unstable)
        agent.scheduler_service.round_supervision._flush(now)
    notice, = repo.get_job(job['job_id'])['attention']['notices']
    assert reads and notice['attempts'] == 0 and notice['status'] == 'pending'
    agent.scheduler_service.round_supervision._flush(max(now+1, notice.get('retry_at', 0))+1)
    assert len(agent.delivery_service.sent) == 1


@pytest.mark.parametrize('owner', OWNERS)
def test_original_and_retried_workflow_offer_same_in_chat_settlement(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
    from agent_py_agent.agent.workflows.models import StepExecutionRecord, WorkflowRunRecord
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, _, _ = _case(tmp_path, owner)
    home = agent.home_paths
    step = StepExecutionRecord('collect', '核对', 'script', 'failed', 1., 2., 1000., False,
        error_code='STEP_EFFECT_UNKNOWN', error_message='合成回执缺失', escalation_result={'effect_outcome': 'unknown'})
    record = WorkflowRunRecord('synthetic-unconfirmed', 'example', home.owner_id, 'scheduled', 'failed', 1., 2., 1000.,
                               failed_step_id=step.step_id, steps=(step,), effect_outcome='unknown')
    store = WorkflowRunStore(home.owner_home_dir)
    store.save_run(record)
    tool = WorkflowsTool(home.owner_home_dir, owner_id=home.owner_id)
    monkeypatch.setattr(tool, '_dispatch', lambda *_args, **_kwargs: record.to_dict())
    first = tool.execute({'action': 'run', 'workflow_id': 'example'})
    repeated = tool.project_persisted_run_outcome(store, store.load_run(record.workflow_run_id))
    retried = repeated.result_envelope
    assert first.error_code == repeated.error_code == 'WORKFLOW_RECONCILIATION_REQUIRED'
    query = first.result_envelope['recovery_query']
    assert query == retried['recovery_query']
    assert query['parameters'] == {'action': 'inspect_run', 'workflow_run_id': record.workflow_run_id}
    assert query['requires_new_user_message'] and query['read_only'] and not query['resume_permitted']
    assert set(query['settle_options']) == {'confirm_done', 'confirm_not_done', 'redo'}
    assert all(term in query['instruction'] for term in ('另发一条消息', '回复', '已发生', '未发生', '重做一次'))
    assert 'workflows(' not in query['instruction'] and '/schedule' not in query['instruction']


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('mode,facts,effect,expected,code', [
    ('script', {'effect_settlement': {'decision': 'closed_unknown'}}, 'failed', 'unknown', 'WORKFLOW_RECONCILIATION_REQUIRED'),
    ('script', {'effect_outcome': 'confirmed', 'effect_settlement': {'decision': 'confirm_done'}}, 'unknown', 'confirmed', 'WORKFLOW_FAILED'),
    ('script', {}, 'failed', 'failed', 'SCHEDULED_TASK_INTERRUPTED'),
    ('llm_skill_analysis', {'effect_started': True}, 'failed', 'failed', 'WORKFLOW_FAILED'),
])
def test_first_and_persisted_run_keep_original_step_decision_and_stop_code(tmp_path, owner, mode, facts, effect, expected, code, monkeypatch):
    from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
    from agent_py_agent.agent.workflows.models import StepExecutionRecord, WorkflowRunRecord
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    agent, _, _ = _case(tmp_path, owner)
    home = agent.home_paths
    step = StepExecutionRecord('step', '核对', mode, 'failed', 1., 2., 1000., False,
        error_code='STEP_FAILED', error_message='合成步骤结尾', escalation_result=facts)
    stop = {'error_code': 'WORKFLOW_PAUSED', 'error_type': 'InterruptedError'} if not facts else {}
    record = WorkflowRunRecord('receipt-identity', 'example', home.owner_id, 'scheduled', 'failed', 1., 2., 1000.,
                               failed_step_id='step', steps=(step,), effect_outcome=effect, breakpoint=stop)
    store = WorkflowRunStore(home.owner_home_dir)
    store.save_run(record)
    tool = WorkflowsTool(home.owner_home_dir, owner_id=home.owner_id)
    monkeypatch.setattr(tool, '_dispatch', lambda params: record.to_dict())
    for outcome in (tool.execute({'action': 'run', 'workflow_id': 'example'}),
                    tool.project_persisted_run_outcome(store, store.load_run(record.workflow_run_id))):
        assert outcome.error_code == code
        assert outcome.result_envelope['effect_outcome'] == expected
        if expected == 'unknown':
            assert outcome.result_envelope['recovery_query']['requires_new_user_message']
            assert '合成步骤结尾' in (outcome.result_envelope.get('error') or outcome.result_envelope['error_message'])


@pytest.mark.parametrize('owner', OWNERS)
@pytest.mark.parametrize('sliced', [False, True], ids=['tick', 'gateway-slice'])
def test_wake_queue_io_failure_delivers_one_direct_decision(tmp_path, owner, sliced, monkeypatch):
    from agent_py_agent.agent.conversation import store_wake_publication

    agent, repo, _, run = _round(tmp_path, owner, readonly=True)
    store = agent.conversation_store
    store.wakes.mark_handled(run['wake_signal_id'])
    scheduler = _runtime(agent, agent.delivery_service)
    advances, attention_writes = [], []

    def unreadable(storage, limit, *, rebuild=False):
        advances.append(storage.wake_queue_dir)
        raise OSError('合成唤醒目录读取失败')

    def unwritable(request, *, blocking=True):
        if (request.get('metadata') or {}).get('scheduler_attention_delivery'):
            attention_writes.append(request['dedupe_key'])
        raise OSError('合成唤醒目录写入失败')

    monkeypatch.setattr(store_wake_publication, 'advance_root_wake_index', unreadable)
    monkeypatch.setattr(store.wakes, 'raise_signal', unwritable)
    start = run['watchdog']['check_at'] + 1
    for step in range(7):
        now = start + 305 * step
        for _ in range(4):
            if sliced:
                scheduler.prepare_tick(now=now, deadline=time.monotonic() + 1)
                scheduler.tick_thread(run['thread_id'], now=now)
            else:
                scheduler.tick(now=now)
            future = agent.scheduler_service.round_supervision.future
            if future is not None:
                future.result(timeout=10)
    assert len(advances) >= 3 and repo.get_active_run(run['run_id'])['watchdog']['wake_decision']
    sent = agent.delivery_service.sent
    assert len(sent) == 1 and '停掉重跑' in sent[0] and '无法读取唤醒记录' in sent[0]
    assert not attention_writes and not _attention_wakes(store)
