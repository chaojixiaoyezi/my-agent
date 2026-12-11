"""PA：监控需处理事项（未确认轮次、同因合并提醒、同因退避、恢复提醒）与 P1-1 外发失败不占住本轮（飞书普通用户与 local/main）。"""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import runtime as conversation_runtime
from agent_py_agent.agent.conversation.control_commands import _monitor_status_text
from agent_py_agent.agent.scheduler import execution as scheduler_execution
from agent_py_agent.agent.scheduler import monitor_attention
from agent_py_agent.agent.scheduler.monitor_attention import (
    NOTICE_ATTEMPTS_MAX_COUNT,
    apply_attention,
    monitor_attention_facts,
    normalize_notice_policy,
    record_notice_results,
)

_OWNERS = {'tui': {'provider': 'local', 'kind': 'main', 'id': 'local/main'},
           'feishu': {'provider': 'feishu', 'kind': 'user', 'id': 'feishu/ou_pa_user'}}


@pytest.fixture(params=sorted(_OWNERS))
def job(request):
    return {'job_id': 'job_pa01', 'alias': 'job01', 'name': '缓存同步', 'status': 'active', 'version': 3,
            'owner': _OWNERS[request.param], 'thread_id': 'thr_1',
            'schedule': {'kind': 'every', 'every_seconds': 120}, 'policy': {'failure_backoff_seconds': 0}}


def _failed(run_id, code='SCRIPT_EXIT_NONZERO', **extra):
    return {'run_id': run_id, 'status': 'failed', 'trigger': 'due', 'error_code': code, 'error_message': 'exit 1', **extra}


# 真实工作流目标轮次的形状（RG B2，见 test_uncertain_workflow_round_names_its_run_and_settle_reaches_it）：response 是宿主账本的
#   TOOL_OPERATION_OUTCOME_UNKNOWN 包装，运行编号只在预览文字里；本轮工作流运行的事实由调度在轮次结束时从运行账本记入
#   target_outcome.workflow_run。
def _uncertain(run_id):
    preview = json.dumps({'workflow_run_id': f'wf_{run_id}', 'status': 'paused_for_resume', 'failed_step_id': 'collect'})
    response = json.dumps({'ok': False, 'error': '工具调用已结束等待，但副作用是否完成仍不确定；系统已阻止自动重做。',
                           'error_code': 'TOOL_OPERATION_OUTCOME_UNKNOWN', 'reported_error_code': 'WORKFLOW_PAUSED',
                           'reported_output_preview': preview}, ensure_ascii=False)
    facts = {'workflow_run_id': f'wf_{run_id}', 'workflow_id': 'sync', 'status': 'paused_for_resume',
             'failed_step_id': 'collect', 'step_error_code': 'SCRIPT_EXIT_NONZERO', 'script_id': 'sync',
             'script_effects': 'undeclared', 'partial_failure': False}
    return _failed(run_id, 'TOOL_OPERATION_OUTCOME_UNKNOWN', execution_target={'kind': 'workflow', 'asset_id': 'sync'},
                   target_outcome={'schema': 'scheduler.target-outcome.v1', 'run_id': run_id, 'status': 'failed',
                                   'error_code': 'TOOL_OPERATION_OUTCOME_UNKNOWN', 'error_message': '副作用是否完成仍不确定',
                                   'response': response, 'workflow_run': facts})


def test_same_cause_failures_notify_once_then_back_off_from_the_third(job):
    first = apply_attention(job, _failed('srun_1'), now=1000.0)
    assert [item['event'] for item in first['attention']['notices']] == ['first_failure']
    assert '连续 3 次起自动拉长间隔' in first['attention']['notices'][0]['text']
    second = apply_attention(first, _failed('srun_2'), now=1120.0)
    assert len(second['attention']['notices']) == 1 and second['attention']['episode']['count'] == 2
    assert not second.get('backoff_until')
    third = apply_attention(second, _failed('srun_3'), now=1240.0)
    assert third['backoff_until'] == 1240.0 + 240  # 间隔 120 秒翻倍
    fifth = apply_attention(apply_attention(third, _failed('srun_4'), now=1500.0), _failed('srun_5'), now=2000.0)
    assert fifth['backoff_until'] == 2000.0 + 960 and fifth['status'] == 'active'  # 默认不自动暂停
    capped = apply_attention(apply_attention(fifth, _failed('srun_6'), now=3000.0), _failed('srun_7'), now=4000.0)
    assert capped['backoff_until'] == 4000.0 + 1800


def test_uncertain_rounds_are_kept_for_a_decision_and_never_pause(job):
    job = apply_attention(job, _uncertain('srun_1'), now=1000.0)
    job = apply_attention(job, _uncertain('srun_2'), now=1120.0)
    attention = job['attention']
    assert [item['event'] for item in attention['notices']] == ['uncertain']
    assert '重做一次' in attention['notices'][0]['text'] and '还没声明副作用' in attention['notices'][0]['text']
    assert [item['workflow_run_id'] for item in attention['uncertain']] == ['wf_srun_1', 'wf_srun_2']
    assert attention['uncertain'][0]['cause_key'] == 'effect_unknown:WORKFLOW_PAUSED:collect'  # 失败步骤不丢
    assert '（运行 wf_srun_1）' in attention['notices'][0]['text']  # 提醒指向工作流运行，而不是调度编号
    assert job['status'] == 'active'
    recovered = apply_attention(job, {'run_id': 'srun_3', 'status': 'done', 'trigger': 'due'}, now=1240.0)
    assert recovered['attention']['notices'][-1]['event'] == 'recovered'
    assert 'episode' not in recovered['attention'] and len(recovered['attention']['uncertain']) == 2
    line = _monitor_status_text({'total': 1, 'active': 1, 'paused': 0, 'running_rules': 0, 'queued_rules': 0,
                                 'waiting_rules': 0, 'attention': monitor_attention_facts([recovered])})
    assert '监控需处理' in line and '重做一次' in line and '/schedule settle' not in line


def test_blocked_by_intentional_pause_notifies_once_and_partial_results_are_exempt(job):
    blocked = _failed('srun_1', 'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE',
                      target_outcome={'reason_code': 'prior_run_unsettled', 'running_run_id': 'wf_hold'})
    job2 = apply_attention(job, blocked, now=1000.0)
    assert [item['event'] for item in job2['attention']['notices']] == ['blocked']
    partial = job2
    for index in range(4):  # 部分失败：提醒一次，不退避、不暂停、不记为未确认
        partial = apply_attention(partial, _failed(f'srun_p{index}', 'WORKFLOW_BATCH_PARTIAL_FAILURE'), now=1100.0 + index)
    assert [item['event'] for item in partial['attention']['notices']] == ['blocked', 'first_failure']
    assert partial['attention']['episode']['count'] == 4 and not partial.get('backoff_until')
    assert not partial['attention'].get('uncertain') and partial['status'] == 'active'
    wrapped = _failed('srun_3', 'TOOL_OPERATION_OUTCOME_UNKNOWN', target_outcome={'response': json.dumps(
        {'error_code': 'TOOL_OPERATION_OUTCOME_UNKNOWN', 'reported_error_code': 'WORKFLOW_BATCH_PARTIAL_FAILURE'})})
    assert not apply_attention(job2, wrapped, now=1200.0)['attention'].get('uncertain')  # 宿主账本包装后仍按部分失败
    # 本轮结果已发往来源路由：失败由结果本身告知，不另发提醒，只记账。
    folded = apply_attention(job, _failed('srun_9', delivery_status='sent'), now=1300.0)
    assert folded['attention']['notices'] == [] and folded['attention']['last_sent']['via'] == 'round_result'
    configured = {**job, 'notice_policy': {'same_cause_pause_after': 2}}
    paused = apply_attention(apply_attention(configured, _failed('srun_1'), now=1.0), _failed('srun_2'), now=2.0)
    assert paused['status'] == 'paused' and paused['paused_reason'] == 'same_cause_failures'
    with pytest.raises(ValueError, match='notice_policy'):
        normalize_notice_policy({'pause_after': 1})


# 函数用途: 额度用完（runtime._finish_quota_scheduler_run 的结算码）按原约定周期不动、不自动暂停：只计同因次数、提醒一次。
def test_provider_quota_rounds_notify_once_without_same_cause_backoff_or_pause(job):
    quota = {**job, 'notice_policy': {'same_cause_pause_after': 2}}
    for index in range(4):
        quota = apply_attention(quota, _failed(f'srun_q{index}', 'PROVIDER_QUOTA_EXHAUSTED'), now=1000.0 + 120 * index)
    assert [item['event'] for item in quota['attention']['notices']] == ['first_failure']
    assert '拉长间隔' not in quota['attention']['notices'][0]['text']  # 不退避就不承诺拉长间隔
    assert quota['attention']['episode']['count'] == 4 and quota['attention']['episode']['cause_key']
    assert not quota.get('backoff_until') and quota['status'] == 'active'
    # 换成同因的普通失败照常从第 3 次起退避、按设置暂停。
    other = apply_attention(apply_attention(quota, _failed('srun_x1'), now=2000.0), _failed('srun_x2'), now=2120.0)
    assert other['status'] == 'paused' and other['paused_reason'] == 'same_cause_failures'


def test_notice_results_are_recorded_and_bounded(job):
    job = apply_attention(job, _failed('srun_1'), now=1.0)
    notice_id = job['attention']['notices'][0]['notice_id']
    for _ in range(NOTICE_ATTEMPTS_MAX_COUNT):
        job = record_notice_results(job, {notice_id: 'failed'}, now=2.0)
    assert job['attention']['notices'][0]['status'] == 'undelivered'
    sent = record_notice_results(job, {notice_id: 'sent'}, now=3.0)
    assert sent['attention']['notices'] == [] and sent['attention']['last_sent']['event'] == 'first_failure'
    assert _monitor_status_text({'total': 1, 'active': 1, 'paused': 0, 'running_rules': 0, 'queued_rules': 0,
                                 'waiting_rules': 0, 'attention': []}).count('\n') == 0


def test_frozen_delivery_settles_the_round_and_keeps_the_wake_for_redelivery(job, monkeypatch):
    calls = {}
    tasks = SimpleNamespace(update_status=lambda payload: None, load=lambda _run_id: SimpleNamespace(status='completed'))
    wakes = SimpleNamespace(mark_handled=lambda wake_id, now: calls.setdefault('handled', wake_id))
    service = SimpleNamespace(conversation_store=SimpleNamespace(tasks=tasks, wakes=wakes),
                              finish=lambda claim, **kw: calls.setdefault('finish', kw),
                              release=lambda claim, now: calls.setdefault('release', True))
    monkeypatch.setattr(scheduler_execution, 'close_scheduled_successor_links', lambda *a, **k: None)
    monkeypatch.setattr(scheduler_execution, '_commit_target_result',
                        lambda *a: SimpleNamespace(outbox_frozen=True, delivery_status='failed'))
    import agent_py_agent.agent.conversation.background_delivery as attention
    import agent_py_agent.agent.conversation.task_run_closeout as closeout
    monkeypatch.setattr(closeout, 'settle_terminal_task_run', lambda *a, **k: None)
    monkeypatch.setattr(attention, 'flush_attention', lambda agent, job_id: calls.setdefault('flushed', job_id))
    claim = SimpleNamespace(run_id='srun_9', run={'thread_id': 'thr_1', 'job_id': job['job_id']})
    scheduler_execution._finish_target_execution(SimpleNamespace(), service, claim, SimpleNamespace(wake_signal_id='wake_9'),
                                                 {}, '{"ok": true}', ok=True, code='', count=0)
    assert calls['finish']['status'] == 'done' and calls['finish']['delivery_status'] == 'pending'
    assert calls['finish']['delivery_reason'] == 'result_pending_delivery:failed'
    assert 'release' not in calls and 'handled' not in calls and calls['flushed'] == job['job_id']


def test_delivery_only_wake_never_executes_without_a_frozen_payload(monkeypatch):
    handled = []
    store = SimpleNamespace(wakes=SimpleNamespace(pending_one=lambda wake_id: None,
                                                  mark_handled=lambda wake_id, now: handled.append(wake_id)))
    scheduler = SimpleNamespace(store=store)
    monkeypatch.setattr(conversation_runtime, '_execute_wake_signal',
                        lambda *a, **k: pytest.fail('delivery-only path must not execute'))
    execution = conversation_runtime._delivery_only_execution(
        scheduler, SimpleNamespace(wake_signal_id='wake_1', to_dict=lambda: {'wake_signal_id': 'wake_1'}), now=1.0)
    assert execution.terminal and handled == ['wake_1']


_PARTIAL_OWNERS = {'tui': ('local', 'main', 'main', 'local'), 'feishu': ('feishu', 'user', 'ou_pa_user', 'feishu')}


@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_partial_foreach_round_notifies_once_and_the_next_round_runs(tmp_path, monkeypatch, owner):
    from pathlib import Path

    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.workflow_store import WorkflowDefinition, WorkflowStepSpec
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.workflows import WorkflowEngine
    from agent_py_agent.tests.test_foreach_partial_failure_signal import HOST_SCRIPT

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    case = w8.asset_case(tmp_path, 'workflow', origin_channel=channel,
                         delivery={'mode': 'origin', 'reply_policy': 'explicit'}, script_code=HOST_SCRIPT)
    assert (case.agent.home_paths.owner_provider, case.agent.home_paths.owner_kind) == (provider, kind)
    case.workflows.save_workflow(WorkflowDefinition(
        AssetDescriptor(id='scheduled_workflow', kind='workflow', name='合成工作流'),
        steps=(WorkflowStepSpec(step_id='one', name='巡检', mode='deterministic_script', script_id='scheduled_script',
                                foreach={'from': 'inputs.hosts', 'batch_size': 1, 'on_batch_error': 'continue',
                                         'as': 'hosts', 'item_id_key': 'host'}),)))
    repo = case.agent.scheduler_repository
    current = repo.get_job(case.job['job_id'])
    hosts = [{'host': name} for name in ('web1', 'down-db', 'web2')]
    rebound = case.tool.execute({'action': 'update', 'job_id': current['job_id'], 'expected_version': current['version'],
        'execution_target': {'kind': 'workflow', 'asset_id': 'scheduled_workflow', 'input_ref': {'inputs': {'hosts': hosts}}},
        'description': '合成：逐台巡检主机'})
    assert rebound.ok, rebound.output
    # 失败后宿主另排的资产修复唤醒（asset_repair_required）走 LLM 路径；测试后端声明原生工具能力，让它照常跑完。
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability
    monkeypatch.setattr(type(case.agent.backend), 'probe_tool_capability', lambda self: ProviderToolCapability(
        self.name, 'local://fixture', 'fixture', False, True, 'test-native'), raising=False)
    case.agent.delivery_service.status = 'sent'
    # RG B3：同因退避从第 3 次起、按设置第 N 次暂停；部分失败必须跑满 3 轮仍不退避、不暂停（即使设置了同因暂停）。
    monkeypatch.setitem(monitor_attention.NOTICE_POLICY_DEFAULTS, 'same_cause_pause_after', 3)
    attempts = case.agent.delivery_service.attempts
    rows, results = [], []
    for due in (1000, 1600, 2200):  # 每 600 秒一轮
        case.agent.scheduler_service.enqueue_ready_runs(now=due)
        case.scheduler.tick(now=due + 1)
        rows.append(repo.history()[0][0])
        results.append(sum('down-db' in item[1].content for item in attempts))
    for row in rows:
        assert row['status'] == 'failed' and 'WORKFLOW_BATCH_PARTIAL_FAILURE' in str(row['response']), row
        assert 'prior_run_unsettled' not in str(row['response'])  # 后一轮真正执行，没被前一轮的运行占住
        # 运行级错误码只是 WORKFLOW_FAILED；部分失败的权威事实来自本轮工作流运行账本。
        assert row['error_code'] == 'WORKFLOW_FAILED' and row['target_outcome']['workflow_run']['partial_failure'] is True
    # MN P-1：同因的部分失败只在第一轮提醒一次（人话，列出失败项），后两轮不再逐轮贴原始回执，次数进 /status。
    assert len({row['run_id'] for row in rows}) == 3 and results == [1, 1, 1]
    sent = [item[1].content for item in attempts if item[1].content.startswith('监控「')]
    assert len(sent) == 1 and '{"' not in sent[0], sent
    job = repo.get_job(case.job['job_id'])
    assert job['attention']['episode']['count'] == 3 and job['attention']['notices'] == []
    assert job['attention']['last_sent']['event'] == 'first_failure'
    assert not job.get('backoff_until') and not job['attention'].get('uncertain')
    assert job['status'] == 'active' and not job.get('paused_reason')
    history, _errors = repo.history()
    assert len(history) == 3 and {row['trigger'] for row in history} == {'due'}  # 没有自动重做的额外一轮
    store = WorkflowEngine(Path(case.agent.home_paths.owner_home_dir)).store
    ids = [row['target_outcome']['workflow_run']['workflow_run_id'] for row in rows]
    assert len(set(ids)) == 3 and all(store.load_run(run_id).status == 'failed' for run_id in ids)


# LLM: 实验室 walk-fail-3：TUI(local/main) 的投递服务对本地会话回 not_applicable，提醒试满 5 次后标 undelivered，TUI 用户一条都
#   收不到。本地会话的送达面就是会话记录：提醒写进来源会话一次（按提醒 id 去重），飞书仍走渠道投递、不另写记录。
# 函数用途: 守住 TUI 与飞书两种 owner 的提醒都能送达且不重复。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_attention_notice_reaches_tui_transcript_and_feishu_channel_once(tmp_path, monkeypatch, owner):
    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.conversation.background_delivery import send_attention_notices
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    case = w8.asset_case(tmp_path, 'script', origin_channel=channel, delivery={'mode': 'origin', 'reply_policy': 'always'})
    case.agent.delivery_service.status = 'not_applicable' if owner == 'tui' else 'sent'
    text = '监控「资产定时」执行失败（SCRIPT_FAILED）：合成原因。后续轮次照常执行。'
    job = {**case.agent.scheduler_repository.get_job(case.job['job_id']), 'attention': {'notices': [
        {'notice_id': 'n1', 'event': 'first_failure', 'cause_key': 'failed:SCRIPT_FAILED:', 'text': text,
         'status': 'pending', 'attempts': 0, 'created_at': 1.0}]}}

    def notices_in_transcript():
        rows = case.agent.conversation_store.messages.recent(job['thread_id'], limit=50)
        return [row for row in rows if (getattr(row, 'metadata', None) or {}).get('monitor_attention_notice')]

    assert send_attention_notices(case.agent, job) == {'n1': 'sent'}
    assert send_attention_notices(case.agent, job) == {'n1': 'sent'}  # 重试（如写回 attention 前进程退出）不重复
    written = notices_in_transcript()
    if owner == 'tui':
        from agent_py_agent.agent.conversation.message_stream import read_background_response_page

        assert len(written) == 1 and written[0].content == text and written[0].role == 'assistant'
        assert written[0].metadata['monitor_attention_notice'] == {'job_id': job['job_id'], 'notice_id': 'n1',
                                                                    'event': 'first_failure'}
        # 12-10 真机：提醒已写进会话记录，但开着的 TUI 只按通知页显示后台消息，没有投递原因的终稿被跳过，用户实时看不到。
        page, _cursor, ok = read_background_response_page(case.agent.conversation_store, job['thread_id'])
        assert ok and [(row['display_kind'], row['content']) for row in page] == [('assistant_response', text)]
    else:
        assert written == [] and [item[1].content for item in case.agent.delivery_service.attempts][-1] == text


# LLM: MN P-1（2026-12-09 真机 l1，job115）：直接执行脚本的监控每轮失败都把原始工具 JSON 贴进会话（25 分钟 6 条），未确认
#   时还另有一条提醒。真实跑 5 轮同因失败再恢复（TUI 与飞书 owner；未确认与确定失败两种原因）：会话只收到首次失败（或未确认）
#   一条、恢复一条，都是人话、不含原始 JSON；/status 显示合并的次数，恢复提醒带上次数。
# 函数用途: 守住直接执行监控"一个事件一条提醒、同因不逐轮刷屏"。
@pytest.mark.parametrize('effects', ['external', 'read_only'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_direct_script_monitor_same_cause_rounds_post_once_then_recovery_once(tmp_path, monkeypatch, owner, effects):
    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.schedule_control import snapshot_monitor_counts
    from agent_py_agent.agent.settings import AgentConfig

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    # 输入 value=7 时写一行 stderr 后退出 1（每轮同一原因），改成 8 后成功。
    code = ('import json,sys\nx=json.load(sys.stdin)\nif x.get("value") == 7:\n'
            '    sys.stderr.write("append failed: side.txt\\n"); sys.exit(1)\nprint(json.dumps({"ok": True}))\n')
    case = w8.asset_case(tmp_path, 'script', origin_channel=channel, script_code=code, script_effects=effects,
                         delivery={'mode': 'origin', 'reply_policy': 'explicit'})
    case.agent.delivery_service.status = 'not_applicable' if owner == 'tui' else 'sent'
    repo, thread_id = case.agent.scheduler_repository, case.job['thread_id']
    # 退避按真实时钟记 backoff_until，本用例用合成时钟按计划间隔（600 秒）推进；退避另有用例，这里关掉以每轮都真跑。
    monkeypatch.setitem(monitor_attention.NOTICE_POLICY_DEFAULTS, 'same_cause_backoff_after', 0)
    for due in (1000, 1600, 2200, 2800, 3400):
        case.agent.scheduler_service.enqueue_ready_runs(now=due)
        case.scheduler.tick(now=due + 1)
    rows = repo.history()[0]
    assert [row['status'] for row in rows] == ['failed'] * 5, rows
    status = _monitor_status_text(snapshot_monitor_counts(case.agent.home_paths))
    assert ('5 轮结果未确认' if effects == 'external' else '同一原因失败 5 次') in status, status
    current = repo.get_job(case.job['job_id'])
    rebound = case.tool.execute({'action': 'update', 'job_id': current['job_id'], 'expected_version': current['version'],
        'execution_target': {'kind': 'script', 'asset_id': 'scheduled_script', 'input_ref': {'inputs': {'value': 8}}},
        'description': '合成：输入改为 8 后脚本成功'})
    assert rebound.ok, rebound.output
    change, = monitor_attention.pending_attention_notices(repo.get_job(current['job_id']))
    assert change['event'] == 'monitor_changed' and '合成：输入改为 8 后脚本成功' in change['text']
    case.agent.scheduler_service.enqueue_ready_runs(now=4000)
    case.scheduler.tick(now=4001)
    assert repo.history()[0][0]['status'] == 'done'
    # MN-2 (b)：恢复那一轮就清掉 /status 的需处理行（未确认轮次仍待裁决时只留未确认那一行）。
    after = _monitor_status_text(snapshot_monitor_counts(case.agent.home_paths))
    assert '同一原因失败' not in after, after
    if owner == 'tui':  # 本地会话的送达面就是来源会话记录
        delivered = [row.content for row in case.agent.conversation_store.messages.recent(thread_id, limit=200)
                     if row.role == 'assistant']
    else:
        delivered = [item[1].content for item in case.agent.delivery_service.attempts]
    assert len(delivered) == 3, delivered
    first, changed, recovered = delivered
    assert changed == change['text']
    assert first.startswith('监控「资产定时」') and (
        '结果未确认' in first and '重做一次' in first and '/schedule' not in first if effects == 'external'
        else '执行失败（SCRIPT_EXIT_NONZERO：append failed: side.txt）' in first and '查看详情' in first and '暂停监控' in first and '/schedule' not in first), first
    assert recovered.startswith('监控「资产定时」已恢复正常') and '失败 5 次' in recovered, recovered
    for text in delivered:
        assert '{"' not in text and 'error_code' not in text and 'TOOL_OPERATION_OUTCOME_UNKNOWN' not in text, text


# LLM: MN-2 (a)（2026-12-09 真机 l4，msg-ede25f1abf024c96）：脚本抛异常退出时，失败提醒的简短原因是启动器回溯的开头
#   （"SCRIPT_EXIT_NONZERO：Traceback (most recent call last): File "<string>"…"），真正的原因是 stderr 最后一行的异常行。
#   真实跑一轮（TUI 与飞书）：回溯超过 500 字（异常行在截断之外）时，简短原因仍是异常行，两个渠道同一正文。
# 函数用途: 守住脚本异常失败提醒的简短原因取 stderr 最后一条有内容的行。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_script_exception_notice_cause_is_the_last_stderr_line(tmp_path, monkeypatch, owner):
    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    # 回溯里会带出这一行源码（超长注释），整段 stderr 远超 500 字，异常行在最后。
    code = ('import sys\nsys.stderr.write("writing side.txt\\n")\n'
            'raise PermissionError(13, "Permission denied", "/private/tmp/side.txt")  # ' + 'x' * 600 + '\n')
    case = w8.asset_case(tmp_path, 'script', origin_channel=channel, script_code=code, script_effects='read_only',
                         delivery={'mode': 'origin', 'reply_policy': 'explicit'})
    case.agent.delivery_service.status = 'not_applicable' if owner == 'tui' else 'sent'
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    assert [row['status'] for row in case.agent.scheduler_repository.history()[0]] == ['failed']
    if owner == 'tui':
        delivered = [row.content for row in case.agent.conversation_store.messages.recent(case.job['thread_id'], limit=50)
                     if row.role == 'assistant']
    else:
        delivered = [item[1].content for item in case.agent.delivery_service.attempts]
    assert len(delivered) == 1, delivered
    assert ("执行失败（SCRIPT_EXIT_NONZERO：PermissionError: [Errno 13] Permission denied: "
            "'/private/tmp/side.txt'）") in delivered[0], delivered[0]
    assert 'Traceback' not in delivered[0] and 'xxxx' not in delivered[0], delivered[0]


# 函数用途: 工作流脚本步骤的失败说明是 stderr 的 Python 回溯时，提醒事实里的步骤原因取最后的异常行（与脚本目标同一规则）。
def test_workflow_script_step_traceback_cause_is_the_exception_line():
    from types import SimpleNamespace

    from agent_py_agent.agent.workflows.run_store import round_attention_facts

    stderr = ('writing side.txt\nTraceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
              '    import runpy,sys,importlib.util as u\n'
              "PermissionError: [Errno 13] Permission denied: '/private/tmp/side.txt'\n\n")
    step = SimpleNamespace(step_id='write', status='failed', error_code='SCRIPT_EXIT_NONZERO', script_id='side',
                           error_message=stderr, escalation_result={})
    record = SimpleNamespace(steps=[step], failed_step_id='write', workflow_run_id='wf_1', workflow_id='wf',
                             status='failed')
    facts = round_attention_facts(record)
    assert facts['step_error_message'] == "PermissionError: [Errno 13] Permission denied: '/private/tmp/side.txt'"
    step.error_message = '步骤 write 失败：\n  输入缺少 path'  # 不是回溯：照旧压成一行
    assert round_attention_facts(record)['step_error_message'] == '步骤 write 失败： 输入缺少 path'


# LLM: MN P-5（2026-12-09 真机 l1）：/schedule settle job115 not_done 1 之后 /schedule history 仍只显示 failed；脚本目标声明了
#   external，attention.uncertain[*].script_effects 却是空串（回执是账本包装，声明只在预览文字里）。真实跑两轮未确认（TUI 与飞书）：
#   待裁决项的副作用声明取自脚本库正式记录；裁决一轮后，经 /schedule 控制入口查看的历史里这一轮显示所记裁决，另一轮显示待裁决。
# 函数用途: 守住脚本目标未确认轮次的副作用声明与历史里的裁决可见（两个渠道同一入口）。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_script_round_records_declared_effects_and_history_shows_the_settle_decision(tmp_path, monkeypatch, owner):
    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    case = w8.asset_case(tmp_path, 'script', origin_channel=channel, script_code='import sys\nsys.exit(1)\n',
                         script_effects='external', delivery={'mode': 'origin', 'reply_policy': 'explicit'})
    case.agent.delivery_service.status = 'not_applicable' if owner == 'tui' else 'sent'
    repo = case.agent.scheduler_repository
    for due in (1000, 1600):
        case.agent.scheduler_service.enqueue_ready_runs(now=due)
        case.scheduler.tick(now=due + 1)
    job = repo.get_job(case.job['job_id'])
    items = job['attention']['uncertain']
    assert [item['script_effects'] for item in items] == ['external', 'external'], items
    scope = (GatewayControlScope('main', 'local', '', resolved_owner=OwnerIdentity.local_main()) if owner == 'tui'
             else GatewayControlScope('synthetic', 'feishu', 'oc_synthetic', metadata={'channel_chat_type': 'p2p'},
                                      resolved_owner=OwnerIdentity.provider_user('feishu', owner_id)))

    def control(text):
        result = execute_schedule_control(case.agent, parse_conversation_control(text), scope)
        assert result.ok, (result.error_code, result.message)
        return result.message

    settled = control(f"/schedule settle {job['job_id']} not_done 1")
    assert '未发生' in settled, settled
    lines = control(f"/schedule history {job['job_id']}").splitlines()[2:]  # 最新在前；裁决的是较早的第 1 个待裁决轮次
    assert len(lines) == 2 and lines[1].endswith('裁决:未发生/接受不确定'), lines
    assert lines[0].endswith('结果未确认:待裁决'), lines


# LLM: RG B2：工作流目标的未确认轮次，target_outcome.response 是宿主账本的 TOOL_OPERATION_OUTCOME_UNKNOWN 包装，运行编号只在
#   预览文字里，提醒只记了调度编号，/schedule settle 的 redo 被拒、done/not_done 到不了工作流运行。真实跑一轮：未声明副作用的
#   脚本退出 1（分类固定为未确认，两种 owner 的沙箱联网能力不同），提醒与待裁决项须指向本轮的工作流运行，裁决须落到该运行。
# 函数用途: 守住监控的未确认轮次能经 /schedule settle 收口到原工作流运行（TUI 与飞书）。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_uncertain_workflow_round_names_its_run_and_settle_reaches_it(tmp_path, monkeypatch, owner):
    from pathlib import Path

    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability
    from agent_py_agent.agent.workflows import WorkflowEngine, script_runner

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    monkeypatch.setattr(script_runner, 'classify_started_failure', lambda **_facts: ('unknown', 'undetermined'))
    case = w8.asset_case(tmp_path, 'workflow', origin_channel=channel,
                         delivery={'mode': 'origin', 'reply_policy': 'explicit'}, script_code='import sys\nsys.exit(1)\n')
    monkeypatch.setattr(type(case.agent.backend), 'probe_tool_capability', lambda self: ProviderToolCapability(
        self.name, 'local://fixture', 'fixture', False, True, 'test-native'), raising=False)
    case.agent.delivery_service.status = 'sent'
    repo = case.agent.scheduler_repository
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    row = repo.history()[0][0]
    response = json.loads(row['target_outcome']['response'])
    assert row['status'] == 'failed' and response['error_code'] == 'TOOL_OPERATION_OUTCOME_UNKNOWN', row
    job = repo.get_job(case.job['job_id'])
    item = job['attention']['uncertain'][0]
    store = WorkflowEngine(Path(case.agent.home_paths.owner_home_dir)).store
    record = store.load_run(item['workflow_run_id'])  # 指向本轮真实的工作流运行，不是调度编号
    assert record.workflow_id == 'scheduled_workflow' and item['scheduler_run_id'] == row['run_id']
    assert item['cause_key'].endswith(':' + record.steps[0].step_id) and item['script_effects'] == 'undeclared'
    sent = [entry[1].content for entry in case.agent.delivery_service.attempts if entry[1].content.startswith('监控「')]
    assert len(sent) == 1 and job['attention']['last_sent']['event'] == 'uncertain'  # 一条提醒，已发出
    assert item['workflow_run_id'] in sent[0] and row['run_id'] not in sent[0]
    assert '脚本 scheduled_script 还没声明副作用' in sent[0] and 'scripts update' not in sent[0]  # 脚本没声明副作用的提示
    redo = settle_monitor_occurrence(case.agent, repo, job, 'redo', 1, channel=channel)
    assert redo['ok'] and redo['redo']['workflow_run_id'], redo
    settled = store.load_run(item['workflow_run_id']).steps[0].escalation_result['effect_settlement']
    assert settled['decision'] == 'redo' and settled['redo_run_id'] == redo['redo']['workflow_run_id']
    assert repo.get_job(case.job['job_id'])['attention']['uncertain'][0]['decision'] == 'redo'


# LLM: l4 真机（12-09 21:2x）：退避跳过的轮次在 /schedule history 里显示“skipped 投递:未知”；跳过的轮次没有投递，须如实写“未投递”。
# 函数用途: 守住两个渠道历史里跳过轮次的投递标签（其余轮次沿原投递状态）。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_history_labels_skipped_rounds_as_not_delivered(tmp_path, monkeypatch, owner):
    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    case = w8.asset_case(tmp_path, 'script', origin_channel=channel, script_code='import sys\nsys.exit(1)\n',
                         script_effects='external', delivery={'mode': 'origin', 'reply_policy': 'explicit'})
    case.agent.delivery_service.status = 'not_applicable' if owner == 'tui' else 'sent'
    repo = case.agent.scheduler_repository
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    original = type(repo).history

    def with_skipped(self, *args, **kwargs):
        history, failures = original(self, *args, **kwargs)
        skipped = {**history[0], 'run_id': 'srun_skipped_backoff', 'status': 'skipped', 'delivery_status': None,
                   'scheduled_for': 1600, 'started_at': None}
        return [skipped, *history], failures

    monkeypatch.setattr(type(repo), 'history', with_skipped)
    scope = (GatewayControlScope('main', 'local', '', resolved_owner=OwnerIdentity.local_main()) if owner == 'tui'
             else GatewayControlScope('synthetic', 'feishu', 'oc_synthetic', metadata={'channel_chat_type': 'p2p'},
                                      resolved_owner=OwnerIdentity.provider_user('feishu', owner_id)))
    result = execute_schedule_control(case.agent, parse_conversation_control(f"/schedule history {case.job['job_id']}"), scope)
    assert result.ok, (result.error_code, result.message)
    lines = result.message.splitlines()[2:]
    assert '  skipped  投递:未投递（本轮跳过）' in lines[0] and '未知' not in lines[0], lines
    assert '投递:未投递' not in lines[1], lines


# LLM: RG B4：网关正常停止（SIGTERM/重启/部署）时，已开工的工作流目标轮次被交回队列。重启后再领取：新构建按派生编号撞号
#   （TOOL_INVALID_ARGUMENTS 运行编号已存在，假失败、无裁决项），旧构建交回的轮次（随机编号）则整轮自动重跑（违背 Q1）。
#   造出同一状态：领取、记开工、上一次领取建的运行被停止打断（paused_for_resume），再交还领取。
# 函数用途: 返回 (调度运行, 上一次领取建的工作流运行或 None)；scheme 为 pinned（新构建编号）、legacy（旧构建随机编号）或 not_started。
def _requeued_after_stop(case, scheme):
    from pathlib import Path

    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.scheduler.service import SchedulerRunClaim
    from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine

    class _Stopped(ScriptRunner):
        def run_script(self, script_id, inputs=None, **_options):
            raise InterruptedError('gateway stopping')

    repo = case.agent.scheduler_repository
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    run = repo.queued_runs(now=1000)[0]
    claim = repo.claim_run(run['run_id'], lease_seconds=30, now=1001)
    case.agent.scheduler_service._prepare_task_link(SchedulerRunClaim(run['run_id'], claim['claim_id'], claim), now=1001)
    repo.mark_run_running(run['run_id'], claim['claim_id'], now=1002)
    previous = None
    if scheme != 'not_started':
        home = Path(case.agent.home_paths.owner_home_dir)
        engine = WorkflowEngine(home)
        engine.runner = _Stopped(home)
        # 首次领取的编号与 e327 的派生式相同（单参数调用在新旧构建上都成立）。
        pinned = {'workflow_run_id': round_workflow_run_id(run['run_id'])} if scheme == 'pinned' else {}
        with pytest.raises(InterruptedError) as caught:
            engine.run_workflow('scheduled_workflow', case.job['execution_target']['input_ref']['inputs'],
                                owner_id=str(case.agent.home_paths.owner_id or ''), concurrency_policy='skip_if_running',
                                **pinned)
        previous = caught.value.record
        assert previous.status == 'paused_for_resume' and previous.breakpoint['error_type'] == 'InterruptedError'
    assert repo.release_run_claim(run['run_id'], claim['claim_id'], now=1003)  # 停止路径把本轮交回队列
    queued = repo.get_active_run(run['run_id'])
    assert queued['status'] == 'queued' and queued['started_at'] == 1002 and queued['claim_epoch'] == 1
    return run, previous


# LLM: B4 合同（与 B1 一致）：上一次领取已开工的轮次绝不重跑、不撞号；本轮记为被中断、结果未确认，一条如实提醒（网关正常停止时
#   这一轮被中断…/schedule settle），待裁决项指向那次运行，settle redo|done|not_done 落到它。从未开工的轮次照常重新执行。
# 函数用途: 守住停止交回队列的工作流目标轮次不被自动重做（新/旧编号方案，TUI 与飞书）。
@pytest.mark.parametrize('scheme', ['pinned', 'legacy', 'not_started'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_round_requeued_by_a_gateway_stop_is_never_rerun(tmp_path, monkeypatch, owner, scheme):
    from pathlib import Path

    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability
    from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    case = w8.asset_case(tmp_path, 'workflow', origin_channel=channel,
                         delivery={'mode': 'origin', 'reply_policy': 'explicit'})
    monkeypatch.setattr(type(case.agent.backend), 'probe_tool_capability', lambda self: ProviderToolCapability(
        self.name, 'local://fixture', 'fixture', False, True, 'test-native'), raising=False)
    case.agent.delivery_service.status = 'sent'
    run, previous = _requeued_after_stop(case, scheme)
    executed = []
    original = ScriptRunner.run_script
    monkeypatch.setattr(ScriptRunner, 'run_script', lambda self, *a, **k: executed.append(1) or original(self, *a, **k))
    case.scheduler.tick(now=1100)  # 重启后再次领取同一轮
    repo = case.agent.scheduler_repository
    row = repo.history()[0][0]
    job = repo.get_job(case.job['job_id'])
    store = WorkflowEngine(Path(case.agent.home_paths.owner_home_dir)).store
    if scheme == 'not_started':  # 上一次领取没建运行：照常执行一次（第二次领取用新编号）
        assert row['status'] == 'done' and executed == [1], row
        assert row['target_outcome']['workflow_run']['workflow_run_id'] == round_workflow_run_id(run['run_id'], 2)
        assert not job.get('attention', {}).get('uncertain')
        return
    assert executed == [] and 'TOOL_INVALID_ARGUMENTS' not in str(row), row  # 不重跑、不撞号
    assert row['status'] == 'failed' and row['error_code'] == 'SCHEDULED_TASK_INTERRUPTED', row
    assert row['target_outcome']['workflow_run']['workflow_run_id'] == previous.workflow_run_id
    item = job['attention']['uncertain'][0]
    assert len(job['attention']['uncertain']) == 1 and item['workflow_run_id'] == previous.workflow_run_id
    assert item['at'] == 1002  # 轮次时间是本轮开工时刻，不是重启后发现的时刻
    sent = [entry[1].content for entry in case.agent.delivery_service.attempts if entry[1].content.startswith('监控「')]
    assert len(sent) == 1 and '网关正常停止时这一轮被中断，结果未确认' in sent[0], sent
    assert previous.workflow_run_id in sent[0] and '重做一次' in sent[0] and '/schedule' not in sent[0]
    assert store.load_run(previous.workflow_run_id).status == 'paused_for_resume'  # 原运行保留，等用户裁决
    redo = settle_monitor_occurrence(case.agent, repo, job, 'redo', 1, channel=channel)
    assert redo['ok'] and redo['redo']['workflow_run_id'], redo
    settled = store.load_run(previous.workflow_run_id).steps[0].escalation_result['effect_settlement']
    assert settled['decision'] == 'redo' and executed == [1]  # 只有用户裁决的 redo 才再跑一次


def _b4r_workflow_case(tmp_path, monkeypatch, owner):
    import agent_py_agent.tests.test_plan_w8_schedule_target as w8
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability

    provider, kind, owner_id, channel = _PARTIAL_OWNERS[owner]
    monkeypatch.setattr(w8, '_agent', lambda path: SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(path / 'home'), my_agent_owner_provider=provider,
        my_agent_owner_kind=kind, my_agent_owner_id=owner_id, enable_plugins=False), path))
    case = w8.asset_case(tmp_path, 'workflow', origin_channel=channel,
                         delivery={'mode': 'origin', 'reply_policy': 'explicit'})
    monkeypatch.setattr(type(case.agent.backend), 'probe_tool_capability', lambda self: ProviderToolCapability(
        self.name, 'local://fixture', 'fixture', False, True, 'test-native'), raising=False)
    case.agent.delivery_service.status = 'not_applicable' if owner == 'tui' else 'sent'
    return case, channel


# Finding 1 (P0): 被停止中断并收口的轮次必须带结构化 effect_outcome="unknown"，绝不触发 policy.on_failure.retry_once 自动重试。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_interrupted_round_never_reserves_retry(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.scheduler.repository import _is_effect_unknown
    from agent_py_agent.agent.workflows import ScriptRunner

    case, _channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    current = repo.get_job(case.job['job_id'])
    repo.update_job(current['job_id'], expected_version=current['version'],
                    patch={'policy': {'on_failure': {'retry_once': True}}}, now=900)
    _requeued_after_stop(case, 'pinned')
    executed = []
    original = ScriptRunner.run_script
    monkeypatch.setattr(ScriptRunner, 'run_script', lambda self, *a, **k: executed.append(1) or original(self, *a, **k))
    case.scheduler.tick(now=1100)
    updated = repo.get_job(case.job['job_id'])
    assert not updated['failure_streak']['retry_run_id']
    assert [r for r in repo.queued_runs(now=2000) if r.get('trigger') == 'failure_retry'] == []
    row = repo.history()[0][0]
    assert executed == [], row
    assert row['error_code'] == monitor_attention.STOP_INTERRUPTED_CODE
    assert row['target_outcome'].get('effect_outcome') == 'unknown'
    assert _is_effect_unknown(row) is True


# Finding 2 (P1): 追加步骤的组合监控实际运行 monitor-<job_id>；重新领取须与解析后的工作流 ID 比较，绝不漏认并重跑组合工作流。
@pytest.mark.parametrize('scheme', ['pinned', 'legacy'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_composed_monitor_recognizes_its_interrupted_run(tmp_path, monkeypatch, owner, scheme):
    from pathlib import Path

    from agent_py_agent.agent.assets.monitor_adapter import save_monitor_binding
    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine

    class _Stopped(ScriptRunner):
        def run_script(self, script_id, inputs=None, **_options):
            raise InterruptedError('gateway stopping')

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    home = Path(case.agent.home_paths.owner_home_dir)
    binding = save_monitor_binding(
        home, case.job['job_id'], workflow_ids=['scheduled_workflow'],
        appended_steps=[{'step_id': 'tail', 'name': 'tail', 'mode': 'deterministic_script',
                         'script_id': 'scheduled_script'}],
    )
    actual = binding['metadata']['execution_target']['asset_id']
    assert actual == f"monitor-{case.job['job_id']}"
    run, _ = _requeued_after_stop(case, 'not_started')
    engine = WorkflowEngine(home)
    engine.runner = _Stopped(home)
    pinned = {'workflow_run_id': round_workflow_run_id(run['run_id'])} if scheme == 'pinned' else {}
    with pytest.raises(InterruptedError) as caught:
        engine.run_workflow(actual, case.job['execution_target']['input_ref']['inputs'],
                            owner_id=str(case.agent.home_paths.owner_id or ''), concurrency_policy='skip_if_running',
                            definition_version=binding['metadata']['composition_version'], **pinned)
    old = caught.value.record
    executed = []
    original = ScriptRunner.run_script
    monkeypatch.setattr(ScriptRunner, 'run_script', lambda self, *a, **k: executed.append(1) or original(self, *a, **k))
    case.scheduler.tick(now=1100)
    row = repo.history()[0][0]
    assert executed == [], row
    assert row['error_code'] == monitor_attention.STOP_INTERRUPTED_CODE
    job = repo.get_job(case.job['job_id'])
    assert job['attention']['uncertain'][0]['workflow_run_id'] == old.workflow_run_id
    settled = settle_monitor_occurrence(case.agent, repo, job, 'not_done', 1, channel=channel)
    assert settled['ok'] and settled['workflow_run_id'] == old.workflow_run_id, settled
    assert engine.store.load_run(old.workflow_run_id).status == 'failed'


# Finding 4 (P1): 旧随机编号回退遇到索引 partial / truncated 时绝不重跑，按无运行编号的未确认中断收口（仅在监控上裁决）；
#   已被后续运行按 superseded_by_next_occurrence 关闭为 failed 的旧运行也能被准确认出。
@pytest.mark.parametrize('mode', ['partial', 'truncated', 'superseded_closed'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_legacy_index_partial_truncated_or_superseded_never_reruns(tmp_path, monkeypatch, owner, mode):
    from pathlib import Path

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine
    from agent_py_agent.agent.workflows.run_list_index import RunListIndex
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    home = Path(case.agent.home_paths.owner_home_dir)
    _run, old = _requeued_after_stop(case, 'legacy')
    if mode == 'partial':
        def _missing_index(*_args, **_kwargs):
            raise FileNotFoundError('index missing')
        monkeypatch.setattr(RunListIndex, 'status_page', _missing_index)
    elif mode == 'truncated':
        monkeypatch.setattr(WorkflowRunStore, 'status_page', lambda *_args, **_kwargs: {
            'runs': [], 'coverage': 'complete', 'truncated': True, 'next_cursor': None, 'read_count': 0, 'issues': []})
    else:
        superseding = WorkflowEngine(home).run_workflow(
            'scheduled_workflow', {'value': 8}, owner_id=str(case.agent.home_paths.owner_id or ''),
            concurrency_policy='skip_if_running')
        assert getattr(superseding, 'status', None) == 'succeeded'
        closed_old = WorkflowRunStore(home).load_run(old.workflow_run_id)
        assert closed_old.status == 'failed'
        assert closed_old.steps[0].escalation_result['closure']['reason'] == 'superseded_by_next_occurrence'
    executed = []
    original = ScriptRunner.run_script
    monkeypatch.setattr(ScriptRunner, 'run_script', lambda self, *a, **k: executed.append(1) or original(self, *a, **k))
    case.scheduler.tick(now=1100)
    row = repo.history()[0][0]
    assert executed == [], row
    assert row['status'] == 'failed' and row['error_code'] == monitor_attention.STOP_INTERRUPTED_CODE
    assert row['target_outcome'].get('effect_outcome') == 'unknown'
    job = repo.get_job(case.job['job_id'])
    item = job['attention']['uncertain'][0]
    if mode == 'superseded_closed':
        assert item['workflow_run_id'] == old.workflow_run_id
        done = settle_monitor_occurrence(case.agent, repo, job, 'done', 1, channel=channel)
        assert done['ok'] and done['workflow_run_id'] == old.workflow_run_id
        assert WorkflowRunStore(home).load_run(old.workflow_run_id).steps[0].escalation_result['effect_settlement']['decision'] == 'confirm_done'
    else:
        assert item['workflow_run_id'] == ''
        refused = settle_monitor_occurrence(case.agent, repo, job, 'redo', 1, channel=channel)
        assert not refused['ok'] and refused['error_code'] == 'WORKFLOW_SETTLE_DECISION_INVALID'
        done = settle_monitor_occurrence(case.agent, repo, job, 'not_done', 1, channel=channel)
        assert done['ok'] and done['workflow_run_id'] == ''


# Finding 5 (P1): epoch 2 写入 running 后、在 B4 收口前进程崩溃，死亡恢复须回溯找到真正存在的工作流运行（epoch 1 或旧随机运行）。
@pytest.mark.parametrize('scheme', ['pinned', 'legacy'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_second_crash_preserves_first_workflow_id(tmp_path, monkeypatch, owner, scheme):
    from pathlib import Path

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler import repository as repository_mod
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    run, old = _requeued_after_stop(case, scheme)
    claim = repo.claim_run(run['run_id'], lease_seconds=1, now=1100)
    repo.mark_run_running(run['run_id'], claim['claim_id'], now=1100)
    monkeypatch.setattr(repository_mod, '_runner_liveness', lambda _run: 'dead')
    repo.recover_interrupted_executions(now=1102)
    job = repo.get_job(case.job['job_id'])
    item = job['attention']['uncertain'][0]
    assert item['workflow_run_id'] == old.workflow_run_id
    assert old.workflow_run_id in job['attention']['notices'][0]['text']
    settled = settle_monitor_occurrence(case.agent, repo, job, 'not_done', 1, channel=channel)
    assert settled['ok'] and settled['workflow_run_id'] == old.workflow_run_id
    record = WorkflowRunStore(Path(case.agent.home_paths.owner_home_dir)).load_run(old.workflow_run_id)
    assert record.steps[0].escalation_result['effect_settlement']['decision'] == 'confirm_not_done'


# Finding 7 (P1): 连续未确认轮次（含 SCHEDULED_TASK_INTERRUPTED 与 ST 的 SCHEDULER_CANCEL_CLEANUP_UNCONFIRMED）
#   按 PA §4 同因只发一条提醒、每轮都可独立裁决，且绝不进入失败退避或自动暂停挡住后续轮次。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_uncertain_rounds_never_feed_backoff_or_pause_including_cancel_unconfirmed(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish

    # 1) 评审数字：默认策略下 120 秒周期监控在 1000/1120/1240 连续三轮被停止中断，不得退避到 1480 挡住 1360 的下一轮。
    default_job = {
        'job_id': 'job_pa01', 'alias': 'job01', 'name': '缓存同步', 'status': 'active', 'version': 3,
        'owner': _OWNERS[owner], 'thread_id': 'thr_1',
        'schedule': {'kind': 'every', 'every_seconds': 120}, 'policy': {'failure_backoff_seconds': 0},
    }
    for index, timestamp in enumerate((1000, 1120, 1240)):
        default_job = apply_attention(default_job, _failed(f'srun_{index}', monitor_attention.STOP_INTERRUPTED_CODE),
                                      now=float(timestamp))
    assert default_job.get('backoff_until', 0) <= 1360
    assert default_job.get('backoff_until', 0) == 0

    # 2) 配置 same_cause_pause_after=1 与普通 failure_pause_after=1 / failure_backoff_seconds=120 时同样不退避、不暂停。
    configured = {
        **default_job, 'attention': {},
        'policy': {'failure_backoff_seconds': 120, 'failure_pause_after': 1},
        'notice_policy': {'same_cause_backoff_after': 3, 'same_cause_pause_after': 1},
    }
    for index, timestamp in enumerate((1000, 1120, 1240)):
        configured = apply_attention(configured, _failed(f'srun_{index}', monitor_attention.STOP_INTERRUPTED_CODE),
                                     now=float(timestamp))
    notices = [n for n in configured['attention']['notices'] if n['event'] == 'uncertain']
    assert len(notices) == 1  # PA §4：同一原因只发一条提醒
    assert [n for n in configured['attention']['notices'] if n['event'] == 'paused'] == []
    assert configured['status'] == 'active' and configured.get('backoff_until', 0) == 0
    assert [r['scheduler_run_id'] for r in configured['attention']['uncertain'] if r['decision'] is None] == [
        'srun_0', 'srun_1', 'srun_2']

    # 3) ST 的 SCHEDULER_CANCEL_CLEANUP_UNCONFIRMED（终态 unknown）走真实仓库终态事务：同样不退避、不暂停，三轮皆可裁决。
    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    cur = repo.get_job(case.job['job_id'])
    repo.update_job(cur['job_id'], expected_version=cur['version'], patch={
        'policy': {'failure_backoff_seconds': 300, 'failure_pause_after': 1},
        'notice_policy': {'same_cause_backoff_after': 2, 'same_cause_pause_after': 1},
    }, now=900)
    run_ids = []
    for index, due in enumerate((1000, 1600, 2200)):
        reserved = repo.reserve_due_runs(now=due)
        assert len(reserved) == 1, f'round {index} blocked at {due}: {repo.get_job(cur["job_id"])}'
        run = reserved[0]
        run_ids.append(run['run_id'])
        claim = repo.claim_run(run['run_id'], lease_seconds=30, now=due + 1)
        repo.mark_run_running(run['run_id'], claim['claim_id'], now=due + 2)
        repo.park_run_waiting(run['run_id'], claim['claim_id'], now=due + 3)
        repo.cancel_job_runs(cur['job_id'], expected_version=repo.get_job(cur['job_id'])['version'])
        waiting = repo.get_active_run(run['run_id'])
        repo.finish_waiting_run(
            run['run_id'],
            SchedulerRunFinish(status='unknown', error_code=monitor_attention.CANCEL_UNCONFIRMED_CODE,
                               error_message='停止后清理未确认', now=due + 5, reexecutable=False),
            expected_waiting=waiting,
            cancel_settlement={'schema': 'scheduler-cancel-self-heal.v1', 'settled_by': 'system', 'settled_at': due + 5},
        )
    after = repo.get_job(cur['job_id'])
    assert after['status'] == 'active' and float(after.get('backoff_until') or 0) == 0.0
    assert int(after.get('consecutive_failures') or 0) == 0
    assert [r['scheduler_run_id'] for r in after['attention']['uncertain'] if r['decision'] is None] == run_ids
    for _ in range(3):
        settled = settle_monitor_occurrence(case.agent, repo, repo.get_job(cur['job_id']), 'not_done', 1, channel=channel)
        assert settled['ok'], settled


# Finding 8 (P1): 16 条上限优先淘汰已裁决项，绝不静默挤掉未裁决项；全部 16 条都是未裁决项而继续溢出时保持有界计数，
#   且提醒与 /schedule history 都明确告知仍有更早的未裁决轮次。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_open_decision_survives_newer_settled_rounds_and_overflow_is_disclosed(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
    from agent_py_agent.agent.scheduler.monitor_attention import (
        UNCERTAIN_MAX_ENTRIES,
        record_uncertain_decision,
    )
    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    # 1) 保留第 1 轮待裁决，随后 16 轮均已裁决：第 1 轮不被挤掉，无未裁决溢出。
    state = {'job_id': 'job_pa01', 'alias': 'job01', 'name': '缓存同步', 'status': 'active', 'version': 3,
             'owner': _OWNERS[owner], 'thread_id': 'thr_1',
             'schedule': {'kind': 'every', 'every_seconds': 120}, 'policy': {'failure_backoff_seconds': 0}}
    for index in range(UNCERTAIN_MAX_ENTRIES + 1):
        state = apply_attention(state, _failed(f'srun_{index}', monitor_attention.STOP_INTERRUPTED_CODE),
                                now=1000.0 + index)
        if index:
            state = record_uncertain_decision(state, -1, 'confirm_done', now=1100.0 + index)
    assert len(state['attention']['uncertain']) == UNCERTAIN_MAX_ENTRIES
    assert [r['scheduler_run_id'] for r in state['attention']['uncertain'] if r['decision'] is None] == ['srun_0']
    assert int(state['attention'].get('uncertain_overflow') or 0) == 0

    # 2) 连续 18 轮全部未裁决：列表保持 16 条有界不膨胀，overflow=2；首次溢出发一条提醒（后续同因溢出不再刷屏），
    #    且 /schedule history 明确告知存在更早的未裁决轮次。
    case, _channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    job_id = case.job['job_id']
    for index in range(UNCERTAIN_MAX_ENTRIES + 2):
        due = 1000 + index * 600
        run = repo.reserve_due_runs(now=due)[0]
        claim = repo.claim_run(run['run_id'], lease_seconds=30, now=due + 1)
        repo.mark_run_running(run['run_id'], claim['claim_id'], now=due + 2)
        repo.finish_run(run['run_id'], claim['claim_id'], SchedulerRunFinish(
            status='failed', error_code=monitor_attention.STOP_INTERRUPTED_CODE,
            error_message='网关停止中断', now=due + 3))
        flush_attention(case.agent, job_id)
    full_job = repo.get_job(job_id)
    assert len(full_job['attention']['uncertain']) == UNCERTAIN_MAX_ENTRIES
    assert full_job['attention']['uncertain_overflow'] == 2
    if owner == 'tui':
        delivered = [row.content for row in case.agent.conversation_store.messages.recent(case.job['thread_id'], limit=50)
                     if (getattr(row, 'metadata', None) or {}).get('monitor_attention_notice')]
    else:
        delivered = [entry[1].content for entry in case.agent.delivery_service.attempts
                     if entry[1].content.startswith('监控「')]
    assert len(delivered) == 2, delivered  # 第 1 轮首次未确认 1 条 + 第 17 轮首次溢出 1 条（第 18 轮不重复刷屏）
    assert '另有 1 轮更早的结果未确认记录未裁决' in delivered[-1], delivered[-1]
    _provider, _kind, owner_id, _ch = _PARTIAL_OWNERS[owner]
    scope = (GatewayControlScope('main', 'local', '', resolved_owner=OwnerIdentity.local_main()) if owner == 'tui'
             else GatewayControlScope('synthetic', 'feishu', 'oc_synthetic', metadata={'channel_chat_type': 'p2p'},
                                      resolved_owner=OwnerIdentity.provider_user('feishu', owner_id)))
    history_res = execute_schedule_control(case.agent, parse_conversation_control(f'/schedule history {job_id}'), scope)
    assert history_res.ok, (history_res.error_code, history_res.message)
    assert '另有 2 轮更早的结果未确认记录未裁决' in history_res.message, history_res.message


# B4R2 Finding 1 (P0): 死亡恢复回溯工作流账本遇到损坏的 publication.sqlite3 等存储读取错误时必须 fail-closed：
#   按结果未知且无 workflow_run_id 收口，绝不中断 recover_interrupted_executions 或 SchedulerService 启动。
@pytest.mark.parametrize('scheme', ['pinned', 'legacy'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_corrupt_workflow_publication_db_never_aborts_recovery_or_startup(tmp_path, monkeypatch, owner, scheme):
    from pathlib import Path

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler import repository as repository_mod
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.scheduler.service import SchedulerService

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    home = Path(case.agent.home_paths.owner_home_dir)
    run, old = _requeued_after_stop(case, scheme)
    pub_db = home / 'data' / 'workflow_runs' / old.workflow_run_id / 'publication.sqlite3'
    assert pub_db.is_file()
    pub_db.write_bytes(b'not-a-valid-sqlite-database')

    claim = repo.claim_run(run['run_id'], lease_seconds=1, now=1100)
    repo.mark_run_running(run['run_id'], claim['claim_id'], now=1100)
    monkeypatch.setattr(repository_mod, '_runner_liveness', lambda _run: 'dead')
    assert repo.recover_interrupted_executions(now=1102) == [run['run_id']]
    row = repo.history()[0][0]
    assert row['run_id'] == run['run_id'] and row['status'] == 'unknown'
    assert row['error_code'] == monitor_attention.RUNNER_DIED_CODE
    assert row['target_outcome']['effect_outcome'] == 'unknown'
    job = repo.get_job(case.job['job_id'])
    item = job['attention']['uncertain'][0]
    assert item['scheduler_run_id'] == run['run_id'] and item['workflow_run_id'] == ''
    refused = settle_monitor_occurrence(case.agent, repo, job, 'redo', 1, channel=channel)
    assert not refused['ok'] and refused['error_code'] == 'WORKFLOW_SETTLE_DECISION_INVALID'
    settled = settle_monitor_occurrence(case.agent, repo, job, 'not_done', 1, channel=channel)
    assert settled['ok'] and settled['workflow_run_id'] == ''

    # 同时验证 epoch=1 的运行目录 publication.sqlite3 损坏时，SchedulerService 构造启动恢复不会崩溃，且不写入不可读的派生 workflow_run_id。
    run2 = repo.reserve_due_runs(now=1600)[0]
    claim2 = repo.claim_run(run2['run_id'], lease_seconds=1, now=1601)
    repo.mark_run_running(run2['run_id'], claim2['claim_id'], now=1601)
    epoch1_dir = home / 'data' / 'workflow_runs' / round_workflow_run_id(run2['run_id'], 1)
    epoch1_dir.mkdir(parents=True, exist_ok=True)
    (epoch1_dir / 'publication.sqlite3').write_bytes(b'damaged-epoch1-sqlite-header')
    monkeypatch.setattr('agent_py_agent.agent.scheduler.service.time.time', lambda: 1610.0)
    SchedulerService(repo, conversation_store=case.agent.conversation_store)
    assert repo.get_active_run(run2['run_id']) is None
    latest = repo.history()[0][0]
    assert latest['run_id'] == run2['run_id'] and latest['status'] == 'unknown'
    job2 = repo.get_job(case.job['job_id'])
    open_items = [entry for entry in job2['attention']['uncertain'] if entry['decision'] is None]
    assert len(open_items) == 1 and open_items[0]['workflow_run_id'] == ''
    settled2 = settle_monitor_occurrence(case.agent, repo, job2, 'done', 1, channel=channel)
    assert settled2['ok'] and settled2['workflow_run_id'] == ''


# B4R2 Finding 4 (P1): 精确派生 ID 查询前代运行遇到瞬时 OSError 等读取异常时必须视为结果未确认并收口，绝不跳过并重跑该轮次。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_exact_prior_run_read_error_closes_uncertain_without_rerun(tmp_path, monkeypatch, owner):
    import errno

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler import execution as execution_mod
    from agent_py_agent.agent.workflows import ScriptRunner
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    run, old = _requeued_after_stop(case, 'pinned')

    real_load = WorkflowRunStore.load_run
    real_exec = execution_mod.execute_scheduled_target
    armed, raised = [], []

    def arm_then_exec(*args, **kwargs):
        armed.append(True)
        return real_exec(*args, **kwargs)

    def one_shot_oserror(self, workflow_run_id):
        if armed and workflow_run_id == old.workflow_run_id and not raised:
            raised.append(workflow_run_id)
            raise OSError(errno.EIO, 'transient prior run read failure')
        return real_load(self, workflow_run_id)

    monkeypatch.setattr(execution_mod, 'execute_scheduled_target', arm_then_exec)
    monkeypatch.setattr(WorkflowRunStore, 'load_run', one_shot_oserror)
    executed = []
    original = ScriptRunner.run_script
    monkeypatch.setattr(ScriptRunner, 'run_script', lambda self, *a, **k: executed.append(1) or original(self, *a, **k))

    case.scheduler.tick(now=1100)
    assert raised == [old.workflow_run_id]
    row = repo.history()[0][0]
    assert executed == [], row
    assert row['status'] == 'failed' and row['error_code'] == monitor_attention.STOP_INTERRUPTED_CODE
    assert row['target_outcome']['effect_outcome'] == 'unknown'
    job = repo.get_job(case.job['job_id'])
    item = job['attention']['uncertain'][0]
    assert item['scheduler_run_id'] == run['run_id'] and item['workflow_run_id'] == ''
    settled = settle_monitor_occurrence(case.agent, repo, job, 'not_done', 1, channel=channel)
    assert settled['ok'] and settled['workflow_run_id'] == ''


# B4R2 Finding 7 (P1): 恢复归档无 error_code 的旧 status="unknown" 行（归档为 SCHEDULER_RUN_OUTCOME_UNKNOWN）
#   必须按结果未确认分类：绝不触发退避或 failure_pause_after=1 暂停，且生成可经 /schedule settle 裁决的待处理项。
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_legacy_unknown_without_error_code_is_uncertain_and_settleable(tmp_path, monkeypatch, owner):
    import json

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    cur = repo.get_job(case.job['job_id'])
    repo.update_job(cur['job_id'], expected_version=cur['version'], patch={
        'policy': {'failure_backoff_seconds': 300, 'failure_pause_after': 1},
        'notice_policy': {'same_cause_backoff_after': 1, 'same_cause_pause_after': 1},
    }, now=950)
    run = repo.reserve_due_runs(now=1000)[0]
    claim = repo.claim_run(run['run_id'], lease_seconds=30, now=1001)
    repo.mark_run_running(run['run_id'], claim['claim_id'], now=1002)
    store = repo._store_snapshot()
    store['runs'][run['run_id']].update(status='unknown', ended_at=1005, updated_at=1005, error_code='', error_message='')
    repo.store_path.write_text(json.dumps(store), encoding='utf-8')

    assert repo.recover_interrupted_executions(now=1010) == [run['run_id']]
    archived = repo.history()[0][0]
    assert archived['status'] == 'unknown' and archived['error_code'] == 'SCHEDULER_RUN_OUTCOME_UNKNOWN'
    after = repo.get_job(cur['job_id'])
    assert after['status'] == 'active'
    assert float(after.get('backoff_until') or 0) == 0.0
    assert int(after.get('consecutive_failures') or 0) == 0
    assert [n['event'] for n in after['attention']['notices']] == ['uncertain']
    open_items = [entry for entry in after['attention']['uncertain'] if entry['decision'] is None]
    assert len(open_items) == 1 and open_items[0]['scheduler_run_id'] == run['run_id']
    settled = settle_monitor_occurrence(case.agent, repo, after, 'not_done', 1, channel=channel)
    assert settled['ok'], settled
    assert len(repo.reserve_due_runs(now=1600)) == 1


# B4R2 Finding 10 (P1): 全部步骤均已成功落盘后进入 _publish_finished_run 收尾期间收到停止信号时，
#   绝不能把已完成的运行改存为无暂停步骤的 paused_for_resume 挡住后续每轮监控；必须完成终态 succeeded 保存，下一轮到期达到 done。
@pytest.mark.parametrize('stop_mode', ['check_stop', 'interrupt_flag'])
@pytest.mark.parametrize('owner', sorted(_PARTIAL_OWNERS))
def test_stop_after_all_steps_succeeded_completes_terminal_save_and_unblocks_next_round(
    tmp_path, monkeypatch, owner, stop_mode
):
    from pathlib import Path

    from agent_py_agent.agent.common.cancellation import (
        CancellationToken,
        bind_cancellation_token,
    )
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted, set_interrupt
    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler.monitor_attention import round_workflow_run_id
    from agent_py_agent.agent.workflows import WorkflowEngine
    from agent_py_agent.agent.workflows import engine as engine_mod
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    case, channel = _b4r_workflow_case(tmp_path, monkeypatch, owner)
    repo = case.agent.scheduler_repository
    home = Path(case.agent.home_paths.owner_home_dir)
    run, _ = _requeued_after_stop(case, 'not_started')
    wf_run_id = round_workflow_run_id(run['run_id'])

    engine = WorkflowEngine(home)
    real_save_step = WorkflowRunStore.save_step_result
    real_check_stop = engine_mod._check_stop
    token = CancellationToken(_external_check=is_interrupted)
    armed = []

    def save_step_then_arm_stop(self, workflow_run_id, step_record, *args, **kwargs):
        saved = real_save_step(self, workflow_run_id, step_record, *args, **kwargs)
        if workflow_run_id == wf_run_id and step_record.step_id == 'one' and step_record.status == 'succeeded':
            if stop_mode == 'check_stop':
                armed.append(True)
            else:
                set_interrupt(True)
                token.cancel('gateway stopping during finalization')
        return saved

    def final_stop_once():
        if armed:
            armed.clear()
            raise InterruptedError('gateway stopping during finalization')
        return real_check_stop()

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowRunStore, 'save_step_result', save_step_then_arm_stop)
        if stop_mode == 'check_stop':
            patch.setattr(engine_mod, '_check_stop', final_stop_once)
        try:
            with bind_cancellation_token(token):
                finished = engine.run_workflow(
                    'scheduled_workflow',
                    case.job['execution_target']['input_ref']['inputs'],
                    owner_id=str(case.agent.home_paths.owner_id or ''),
                    concurrency_policy='skip_if_running',
                    workflow_run_id=wf_run_id,
                )
        finally:
            set_interrupt(False)

    persisted = engine.store.load_run(wf_run_id)
    assert finished.status == 'succeeded' and persisted.status == 'succeeded', persisted.to_dict()
    assert persisted.effect_outcome == 'confirmed'
    assert [step.status for step in persisted.steps] == ['succeeded']

    # 即使网关在调度器落回执前退出、本轮被交回队列重领并经 /schedule settle 收口，下一轮到期也必须顺利达到 done。
    case.scheduler.tick(now=1100)
    first_hist = repo.history()[0][0]
    assert first_hist['run_id'] == run['run_id'] and first_hist['error_code'] == monitor_attention.STOP_INTERRUPTED_CODE
    settled = settle_monitor_occurrence(case.agent, repo, repo.get_job(case.job['job_id']), 'done', 1, channel=channel)
    assert settled['ok'], settled

    case.agent.scheduler_service.enqueue_ready_runs(now=1600)
    case.scheduler.tick(now=1601)
    latest_hist = repo.history()[0][0]
    assert latest_hist['run_id'] != run['run_id']
    assert latest_hist['status'] == 'done', latest_hist










