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
    assert 'redo' in attention['notices'][0]['text'] and 'effects' in attention['notices'][0]['text']
    assert [item['workflow_run_id'] for item in attention['uncertain']] == ['wf_srun_1', 'wf_srun_2']
    assert attention['uncertain'][0]['cause_key'] == 'effect_unknown:WORKFLOW_PAUSED:collect'  # 失败步骤不丢
    assert '（运行 wf_srun_1）' in attention['notices'][0]['text']  # 提醒指向工作流运行，而不是调度编号
    assert job['status'] == 'active'
    recovered = apply_attention(job, {'run_id': 'srun_3', 'status': 'done', 'trigger': 'due'}, now=1240.0)
    assert recovered['attention']['notices'][-1]['event'] == 'recovered'
    assert 'episode' not in recovered['attention'] and len(recovered['attention']['uncertain']) == 2
    line = _monitor_status_text({'total': 1, 'active': 1, 'paused': 0, 'running_rules': 0, 'queued_rules': 0,
                                 'waiting_rules': 0, 'attention': monitor_attention_facts([recovered])})
    assert '监控需处理' in line and '/schedule settle job01' in line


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
    assert len({row['run_id'] for row in rows}) == 3 and results == [1, 2, 3]  # 每轮一条结果（列出失败项）即本轮提醒
    assert not any(item[1].content.startswith('监控「') for item in attempts)  # 没有另发的需处理提醒
    job = repo.get_job(case.job['job_id'])
    assert job['attention']['episode']['count'] == 3 and job['attention']['notices'] == []
    assert job['attention']['last_sent']['via'] == 'round_result'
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
        assert len(written) == 1 and written[0].content == text and written[0].role == 'assistant'
        assert written[0].metadata['monitor_attention_notice'] == {'job_id': job['job_id'], 'notice_id': 'n1',
                                                                    'event': 'first_failure'}
    else:
        assert written == [] and [item[1].content for item in case.agent.delivery_service.attempts][-1] == text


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
    assert 'scripts update script_id=scheduled_script effects=' in sent[0]  # 脚本没声明副作用的提示
    redo = settle_monitor_occurrence(case.agent, repo, job, 'redo', 1, channel=channel)
    assert redo['ok'] and redo['redo']['workflow_run_id'], redo
    settled = store.load_run(item['workflow_run_id']).steps[0].escalation_result['effect_settlement']
    assert settled['decision'] == 'redo' and settled['redo_run_id'] == redo['redo']['workflow_run_id']
    assert repo.get_job(case.job['job_id'])['attention']['uncertain'][0]['decision'] == 'redo'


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
    assert previous.workflow_run_id in sent[0] and '/schedule settle' in sent[0]
    assert store.load_run(previous.workflow_run_id).status == 'paused_for_resume'  # 原运行保留，等用户裁决
    redo = settle_monitor_occurrence(case.agent, repo, job, 'redo', 1, channel=channel)
    assert redo['ok'] and redo['redo']['workflow_run_id'], redo
    settled = store.load_run(previous.workflow_run_id).steps[0].escalation_result['effect_settlement']
    assert settled['decision'] == 'redo' and executed == [1]  # 只有用户裁决的 redo 才再跑一次
