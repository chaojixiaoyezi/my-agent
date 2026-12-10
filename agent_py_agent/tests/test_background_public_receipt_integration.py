"""原调度/后台主模型/投递链的回执回归；模型与外发是替身，其余使用正式事务和原账。"""
from __future__ import annotations

import math

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.contracts.background_public_receipt import BackgroundPublicReceiptError
from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentRuntime
from agent_py_agent.tests.test_background_public_receipt_contract import _LIVE_PROSE, _body
from agent_py_agent.tests.test_scheduler_im_l_integration import im_case
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery


def _split_attempts(channels, job_id: str):
    prefix = f'monitor-attention:{job_id}:'
    public = [item for item in channels.attempts if not item[0].idempotency_key.startswith(prefix)]
    notices = [item for item in channels.attempts if item[0].idempotency_key.startswith(prefix)]
    assert len(public) + len(notices) == len(channels.attempts)
    return public, notices


# LLM: 夹具通过正式schedule create建立冻结策略，后端只回复测试数据；不代被测agent修改任务产物或私有来源。
# 函数用途: 给真实调度链装上无网络的脚本模型与渠道运输，并记录真实调用数。
def _case(tmp_path, replies, *, delivery=None, channel='feishu'):
    delivery = delivery or {'mode': 'origin', 'reply_policy': 'explicit'}
    case = _tui_case(tmp_path, delivery) if channel == 'tui' else im_case(tmp_path, group=True, delivery=delivery)
    prompts = []

    def generate(prompt, *_args, **_kwargs):
        prompts.append(prompt)
        assert len(prompts) <= len(replies), '额外业务/表达模型调用不符合声明预算'
        # 刻意提供假的宿主完成字段，真实模型生成出口必须覆盖它们。
        return ModelResponse(text=replies[len(prompts) - 1], backend='synthetic',
            public_receipt={'notification_intent': 'internal_only'}, internal_response='untrusted provider field')

    case.backend.generate = generate
    channels = _RetryDelivery()
    channels.status = 'sent'
    runtime = BackgroundMainAgentRuntime(agent=case.agent, store=case.store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': case.store,
        'scheduler_service': case.agent.scheduler_service})
    return case, prompts, channels, scheduler


# LLM: 与 im_case 同一条正式 schedule create 路径，只把发起会话换成 local/main 的 TUI 线程；模型仍由 _case 注入脚本替身。
# 函数用途: 给回执回归提供与飞书同形的 TUI（local/main）显式公开回执计划。
def _tui_case(tmp_path, delivery):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime.loop_support import RunParams
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_scheduler_runtime import _Backend

    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / 'home'), enable_tools=False,
                                    orphan_supervision_interval_seconds=0), tmp_path)
    agent.backend = _Backend()
    store = agent.conversation_store
    thread = store.threads.get_or_create({'canonical_user_id': 'local', 'channel': 'tui', 'channel_user_id': 'local',
        'channel_conversation_id': 'local', 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir), 'cwd': str(tmp_path), 'now': 900})
    agent._current_run_params = RunParams(request_id='create-tui-plan',
                                          task_attributes={'conversation_thread_id': thread.thread_id})
    outcome = ScheduleTool(agent).execute({'action': 'create', 'description': '合成监控说明', 'name': '合成提醒',
        'prompt': '整理自己的合成资料', 'schedule_kind': 'every', 'every_seconds': 600,
        'execution': {'mode': 'followup'}, 'delivery': delivery})
    assert outcome.ok, outcome.output
    job = agent.scheduler_repository.list_jobs()[0][0]
    return SimpleNamespace(agent=agent, store=store, thread=thread, job=job, backend=agent.backend)


def test_explicit_no_public_content_keeps_monitor_success_without_extra_model_call(tmp_path):
    case, prompts, channels, scheduler = _case(tmp_path, [_body('internal_only', '', '内部完成，无公开内容。')])
    reports = scheduler.tick(now=case.job['next_run_at'])
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done', history
    assert history[0]['delivery_status'] == 'suppressed'
    assert len(prompts) == 1 and not channels.attempts and reports[0].wake_handled
    run_thread = history[0]['thread_id']
    rows = case.store.messages.recent(run_thread, limit=0)
    assert any(row.metadata.get('internal_execution_result') == '内部完成，无公开内容。' for row in rows)
    assert not any(row.content == '内部完成，无公开内容。' for row in rows)


def test_real_provider_json_fence_completes_original_scheduler_without_public_send(tmp_path):
    internal = '合成监控静默检查执行完毕。样本数 3，全部探测成功，未发现异常，无需对外通知。'
    text = '```json\n' + _body('internal_only', '', internal) + '\n```'
    case, prompts, channels, scheduler = _case(tmp_path, [text])
    reports = scheduler.tick(now=case.job['next_run_at'])
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done' and history[0]['delivery_status'] == 'suppressed'
    assert len(prompts) == 1 and not channels.attempts and reports[0].wake_handled
    rows = case.store.messages.recent(history[0]['thread_id'], limit=0)
    assert any(row.metadata.get('internal_execution_result') == internal for row in rows)
    assert not any(row.content == text or row.content == internal for row in rows)


@pytest.mark.parametrize('wrap', ['说明\n{body}', '{body}\n后记'])
def test_mixed_receipt_repairs_once_and_publishes_only_the_corrected_envelope(tmp_path, wrap):
    public = '唯一修复回执。'
    original = wrap.format(body=_body(public='不可先发布的原响应。'))
    case, prompts, channels, scheduler = _case(tmp_path, [original, _body(public=public)])

    reports = scheduler.tick(now=case.job['next_run_at'])

    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done' and history[0]['delivery_status'] == 'sent'
    assert len(prompts) == 2 and len(channels.attempts) == 1 and reports[0].wake_handled
    assert channels.attempts[0][1].content == public
    rows = case.store.messages.recent(case.thread.thread_id, limit=0)
    metadata = next(row for row in rows if row.content == public).metadata['public_receipt']
    assert metadata['execution_source']['purpose'] == 'main'
    assert metadata['public_source']['purpose'] == 'background_receipt_repair'
    assert metadata['execution_source']['call_id'] != metadata['public_source']['call_id']
    assert '只输出一个完整 JSON 对象' in prompts[1]
    assert '不可先发布的原响应' not in prompts[1]


@pytest.mark.parametrize('wrap', ['```python\n{body}\n```',
    '```json\n{body}\n```\n```json\n{body}\n```'])
def test_ambiguous_or_non_json_wrapper_cannot_silently_complete_or_reexecute(tmp_path, wrap):
    case, prompts, channels, scheduler = _case(tmp_path, [wrap.format(body=_body('internal_only', ''))])
    with pytest.raises(BackgroundPublicReceiptError) as caught:
        scheduler.tick(now=case.job['next_run_at'])
    assert caught.value.error_code == 'BACKGROUND_RECEIPT_CONTRACT_INVALID'
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'failed'
    public_attempts, notice_attempts = _split_attempts(channels, case.job['job_id'])
    assert len(prompts) == 1 and not public_attempts and len(notice_attempts) == 1
    assert scheduler.tick(now=case.job['next_run_at'] + 31) == [] and len(prompts) == 1
    assert _split_attempts(channels, case.job['job_id']) == ([], notice_attempts)


def test_explicit_public_json_only_reaches_original_group_and_preserves_source(tmp_path):
    public = '{"legitimate_json":true,"count":3}'
    case, prompts, channels, scheduler = _case(tmp_path, [_body(public=public)])
    reports = scheduler.tick(now=case.job['next_run_at'])
    assert len(prompts) == 1 and len(channels.attempts) == 1
    context, envelope, _ = channels.attempts[0]
    assert context.target == 'oc_group' and envelope.content == public
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done' and history[0]['delivery_status'] == 'sent'
    rows = case.store.messages.recent(case.thread.thread_id, limit=0)
    saved = next(row for row in rows if row.content == public)
    source = saved.metadata['public_receipt']['execution_source']
    assert source['purpose'] == 'main' and source['thread_id'] == history[0]['thread_id']
    assert source['call_id'] and reports[0].wake_handled


def test_explicit_missing_public_reply_adds_only_one_expression_call(tmp_path):
    case, prompts, channels, scheduler = _case(tmp_path, [_body(public=''), '根据本次检查，有一项事项需要关注。'])
    scheduler.tick(now=case.job['next_run_at'])
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done' and history[0]['delivery_status'] == 'sent'
    assert len(prompts) == 2 and len(channels.attempts) == 1
    assert channels.attempts[0][1].content == '根据本次检查，有一项事项需要关注。'
    assert 'internal_result_is_model_authored' in prompts[1]


@pytest.mark.parametrize('delivery', [{'mode': 'origin'}, {'mode': 'local'}, {'mode': 'none'}])
def test_legacy_or_local_delivery_has_no_completion_schema_or_extra_call(tmp_path, delivery):
    case, prompts, channels, scheduler = _case(tmp_path, ['{"normal_json":true}'], delivery=delivery)
    scheduler.tick(now=case.job['next_run_at'])
    assert len(prompts) == 1 and '[background-result-contract]' not in prompts[0]
    if delivery['mode'] == 'origin':
        assert channels.attempts[0][1].content == '{"normal_json":true}'
    else:
        assert not channels.attempts


# LLM: 重投沿原尝试账的截止时间，不能假设模型和事务在一秒内结束；仍验证截止前零副作用与到期后冻结信封。
# 函数用途: 用真实持久重试时间检查公开回执拒收后的退避和恢复，模型、运输仍仅为替身。
def test_explicit_final_failure_freezes_public_envelope_and_cold_retry_has_zero_model_call(tmp_path):
    case, prompts, channels, scheduler = _case(tmp_path, [_body(public='原运行的公开内容。')])
    channels.status = 'rejected'
    assert scheduler.tick(now=case.job['next_run_at']) == []
    pending = case.store.wakes.pending()[0]
    frozen = pending.metadata['owner_delivery']
    assert frozen['content'] == '原运行的公开内容。'
    assert frozen['message_metadata']['public_receipt']['public_source']['purpose'] == 'main'
    state, error = case.store.wakes.attempts.state_report(pending.wake_signal_id)
    assert error is None and state.redelivery_failures == 1
    retry_at = state.next_attempt_at
    assert retry_at > case.job['next_run_at']
    channels.status = 'sent'
    assert scheduler.tick(now=math.nextafter(retry_at, -math.inf)) == []
    assert len(prompts) == len(channels.attempts) == 1
    reports = scheduler.tick(now=retry_at)
    assert reports and reports[0].wake_handled and len(prompts) == 1
    assert [item[1].content for item in channels.attempts] == ['原运行的公开内容。', '原运行的公开内容。']


def test_nonempty_unmanaged_final_cannot_bypass_explicit_contract_via_provider_metadata(tmp_path):
    case, prompts, channels, scheduler = _case(tmp_path, ['{"unmanaged_classification":true}'])
    with pytest.raises(BackgroundPublicReceiptError) as caught:
        scheduler.tick(now=case.job['next_run_at'])
    assert caught.value.error_code == 'BACKGROUND_RECEIPT_CONTRACT_INVALID'
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'failed', history
    assert history[0]['delivery_status'] != 'sent'
    public_attempts, notice_attempts = _split_attempts(channels, case.job['job_id'])
    assert len(prompts) == 1 and not public_attempts and len(notice_attempts) == 1
    assert 'unmanaged_classification' not in str(case.store.messages.recent(case.thread.thread_id, limit=0))
    assert scheduler.tick(now=case.job['next_run_at'] + 31) == [] and len(prompts) == 1
    assert _split_attempts(channels, case.job['job_id']) == ([], notice_attempts)


@pytest.mark.parametrize('fault', ['purpose', 'run', 'thread'])
def test_real_core_no_tools_ordinary_json_still_rejects_wrong_call_source(tmp_path, monkeypatch, fault):
    from dataclasses import replace

    from agent_py_agent.agent.agent_core.model import response_provenance as source

    case, prompts, channels, scheduler = _case(tmp_path, ['{"normal_json":true}'], delivery={'mode': 'origin'})
    stamp = source.stamp_response_provenance

    def corrupted_stamp(params, ledger, call_id, response):
        stamp(params, ledger, call_id, response)
        field = {'purpose': 'purpose', 'run': 'run_id', 'thread': 'thread_id'}[fault]
        response.response_provenance = replace(response.response_provenance, **{field: 'decision' if fault == 'purpose' else 'other'})

    monkeypatch.setattr(source, 'stamp_response_provenance', corrupted_stamp)
    code = 'MODEL_RESPONSE_PURPOSE_MISMATCH' if fault == 'purpose' else 'MODEL_RESPONSE_PROVENANCE_MISMATCH'
    with pytest.raises(BackgroundPublicReceiptError) as caught:
        scheduler.tick(now=case.job['next_run_at'])
    assert caught.value.error_code == code and code not in str(caught.value)
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'failed' and history[0]['error_code'] == code
    public_attempts, notice_attempts = _split_attempts(channels, case.job['job_id'])
    assert not public_attempts and len(notice_attempts) == 1 and len(prompts) == 1


def test_disabled_contract_retains_typed_scheduler_error_without_model_or_retry(tmp_path):
    from dataclasses import replace

    from agent_py_agent.agent.contracts.background_public_receipt import (
        BackgroundPublicReceiptError,
    )

    case, prompts, channels, scheduler = _case(tmp_path, [_body()])
    case.agent.config = replace(case.agent.config, background_public_receipt_contract_enabled=False)
    with pytest.raises(BackgroundPublicReceiptError) as caught:
        scheduler.tick(now=case.job['next_run_at'])
    assert caught.value.error_code == 'BACKGROUND_RECEIPT_CONTRACT_DISABLED'
    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'failed'
    assert history[0]['error_code'] == 'BACKGROUND_RECEIPT_CONTRACT_DISABLED'
    public_attempts, notice_attempts = _split_attempts(channels, case.job['job_id'])
    assert not prompts and not public_attempts and len(notice_attempts) == 1
    assert scheduler.tick(now=case.job['next_run_at'] + 31) == []
    assert not prompts and _split_attempts(channels, case.job['job_id']) == ([], notice_attempts)


_LOG_SAMPLE = '日志摘录：\n```text\nERROR synthetic case 1\n```'


@pytest.mark.parametrize('wrap', ['检查结果如下：\n{body}', '说明\n```json\n{body}\n```'])
@pytest.mark.parametrize('intent', ['publish', 'internal_only'])
def test_mixed_receipt_with_markdown_value_repairs_once_through_scheduler(tmp_path, wrap, intent):
    original = wrap.format(body=_body(public=_LOG_SAMPLE))
    corrected = _body(intent, _LOG_SAMPLE if intent == 'publish' else '', '内部完成。')
    case, prompts, channels, scheduler = _case(tmp_path, [original, corrected])

    reports = scheduler.tick(now=case.job['next_run_at'])

    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done', history
    assert len(prompts) == 2 and reports[0].wake_handled
    if intent == 'publish':
        assert history[0]['delivery_status'] == 'sent'
        assert len(channels.attempts) == 1 and channels.attempts[0][1].content == _LOG_SAMPLE
    else:
        assert history[0]['delivery_status'] == 'suppressed' and not channels.attempts
    rows = case.store.messages.recent(case.thread.thread_id, limit=0)
    assert not any(row.content == original for row in rows)
    assert scheduler.tick(now=case.job['next_run_at'] + 31) == [] and len(prompts) == 2


def test_pending_attachment_repairs_suppression_once_through_scheduler(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.tool_loop import background_public_receipt

    # 注入已核实的待交付义务，后续的模型修复、调度记账和外发走正式链路。
    monkeypatch.setattr(background_public_receipt, '_has_pending_delivery_artifacts',
                        lambda _params, *, agent=None: True)
    public = '这项检查有待交付附件。'
    internal = '原始合成检查已经运行。'
    case, prompts, channels, scheduler = _case(tmp_path, [_body('internal_only', '', internal), public])
    scheduler.tick(now=case.job['next_run_at'])

    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done'
    assert len(prompts) == 2 and len(channels.attempts) == 1
    assert channels.attempts[0][1].content == public
    assert '"attachments_required": true' in prompts[1]
    rows = case.store.messages.recent(history[0]['thread_id'], limit=0)
    assert any(row.metadata.get('internal_execution_result') == internal for row in rows)


# LLM: Live P-6：显式回执轮的模型最终回复是纯文字告警。现在走唯一一次零工具格式修复，修复请求带上它自己的原答复，
#   修复成功后只公开修复后的回执一次；TUI 与飞书同一条路径。
# 函数用途: 钉住纯文字告警经一次修复按原策略送达，不重跑业务、不额外调用模型。
@pytest.mark.parametrize('channel', ['feishu', 'tui'])
def test_prose_alert_repairs_once_and_reaches_the_user(tmp_path, channel):
    case, prompts, channels, scheduler = _case(tmp_path, [_LIVE_PROSE, _body(public=_LIVE_PROSE)], channel=channel)

    reports = scheduler.tick(now=case.job['next_run_at'])

    history, errors = case.agent.scheduler_repository.history()
    assert not errors and history[0]['status'] == 'done', history
    assert len(prompts) == 2 and reports[0].wake_handled
    assert _LIVE_PROSE in prompts[1] and '按本合同重新输出同一答复' in prompts[1]
    rows = case.store.messages.recent(case.thread.thread_id, limit=0)
    assert [row.content for row in rows if row.content == _LIVE_PROSE] == [_LIVE_PROSE]
    assert [item[1].content for item in channels.attempts] == [_LIVE_PROSE]


# LLM: 修复仍不合格时整轮失败，但失败记录与监控提醒给人看：说明本轮回复格式不对，附有界净化、标明未核验的模型原文，
#   错误码在提醒里只出现一次；不公开未核验原文、不重跑业务。
# 函数用途: 钉住纯文字告警在修复失败后仍经失败提醒到达用户，TUI 与飞书一致。
@pytest.mark.parametrize('channel', ['feishu', 'tui'])
def test_failed_prose_repair_fails_with_a_readable_notice_carrying_the_alert(tmp_path, channel):
    case, prompts, channels, scheduler = _case(tmp_path, [_LIVE_PROSE, '还是一句纯文字。'], channel=channel)
    with pytest.raises(BackgroundPublicReceiptError) as caught:
        scheduler.tick(now=case.job['next_run_at'])

    assert caught.value.error_code == 'BACKGROUND_RECEIPT_CONTRACT_INVALID'
    history, errors = case.agent.scheduler_repository.history()
    run = history[0]
    assert not errors and run['status'] == 'failed' and run['error_code'] == 'BACKGROUND_RECEIPT_CONTRACT_INVALID'
    assert 'BACKGROUND_RECEIPT' not in run['error_message']
    unverified_quote = f'模型原文（未经核验）：「{_LIVE_PROSE}」'
    assert unverified_quote in run['error_message']
    assert len(prompts) == 2
    public_attempts, attention_attempts = _split_attempts(channels, case.job['job_id'])
    assert not public_attempts
    assert len(attention_attempts) == 1
    notice_ctx, notice_env, _notice_rcpt = attention_attempts[0]
    assert notice_ctx.mode == 'proactive'
    assert unverified_quote in notice_env.content
    assert notice_env.content.count('BACKGROUND_RECEIPT_CONTRACT_INVALID') == 1
    rows = [row for thread_id in {case.thread.thread_id, run['thread_id']}
            for row in case.store.messages.recent(thread_id, limit=0)]
    notice_rows = [row for row in rows if dict(row.metadata or {}).get('monitor_attention_notice')]
    non_notice_rows = [row for row in rows if not dict(row.metadata or {}).get('monitor_attention_notice')]
    assert non_notice_rows and not any(_LIVE_PROSE in row.content for row in non_notice_rows)
    assert not any(dict(row.metadata or {}).get('public_receipt') for row in rows)
    assert not any(_LIVE_PROSE in str(dict(row.metadata or {}).get('internal_execution_result') or '') for row in rows)
    if channel == 'tui':
        assert len(notice_rows) == 1
        notice_row = notice_rows[0]
        assert notice_row.metadata['monitor_attention_notice']['event'] == 'first_failure'
        assert unverified_quote in notice_row.content
        assert notice_row.content.count('BACKGROUND_RECEIPT_CONTRACT_INVALID') == 1
    else:
        assert notice_rows == []
        assert (notice_ctx.channel, notice_ctx.target) == ('feishu', 'oc_group')
    job = case.agent.scheduler_repository.get_job(case.job['job_id'])
    assert job['attention']['notices'] == []
    assert job['attention']['last_sent']['event'] == 'first_failure'


def test_failed_prose_repair_delivers_first_failure_notice_for_feishu_user_owner(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.capability.config import CapabilityConfig
    from agent_py_agent.agent.conversation.host_actor import actor_from_scope
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.tool import ScheduleTool
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.tests.test_scheduler_runtime import _Backend

    config = replace(
        AgentConfig(my_agent_home=str(tmp_path / 'home'), enable_tools=False, orphan_supervision_interval_seconds=0),
        my_agent_owner_provider='feishu', my_agent_owner_kind='user', my_agent_owner_id='ou_user_synthetic',
    )
    agent = SimpleAgent(config, tmp_path)
    agent._capability_config_runtime_snapshot = SimpleNamespace(config=CapabilityConfig(im_scheduled_tasks_background=True))
    agent.backend = _Backend()
    prompts = []

    def generate(prompt, *_args, **_kwargs):
        prompts.append(prompt)
        return ModelResponse(text=[_LIVE_PROSE, '还是一句纯文字。'][len(prompts) - 1], backend='synthetic')

    agent.backend.generate = generate
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        'canonical_user_id': 'ou_user_synthetic', 'channel': 'feishu',
        'channel_user_id': 'ou_user_synthetic', 'channel_conversation_id': 'oc_p2p_synthetic',
        'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir),
        'cwd': str(tmp_path), 'now': 900,
    })
    agent._current_run_params = SimpleNamespace(
        request_id='create-feishu-user-plan', task_attributes={'conversation_thread_id': thread.thread_id},
    )
    agent._current_run_params.host_channel_actor = actor_from_scope(
        agent, SimpleNamespace(channel='feishu', channel_user_id='ou_user_synthetic', channel_conversation_id='oc_p2p_synthetic'),
        thread.thread_id, 'create-feishu-user-plan',
    )
    created = ScheduleTool(agent).execute({
        'action': 'create', 'description': '合成用户监控说明', 'name': '用户合成提醒', 'prompt': '整理自己的合成资料',
        'schedule_kind': 'every', 'every_seconds': 600, 'execution': {'mode': 'followup'},
        'delivery': {'mode': 'origin', 'reply_policy': 'explicit'},
    })
    assert created.ok, created.output
    job = agent.scheduler_repository.list_jobs()[0][0]
    channels = _RetryDelivery()
    channels.status = 'sent'
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': store, 'scheduler_service': agent.scheduler_service})

    with pytest.raises(BackgroundPublicReceiptError) as caught:
        scheduler.tick(now=job['next_run_at'])
    assert caught.value.error_code == 'BACKGROUND_RECEIPT_CONTRACT_INVALID'
    run = agent.scheduler_repository.history()[0][0]
    attention_prefix = f"monitor-attention:{job['job_id']}:"
    assert len(channels.attempts) == 1
    ctx, env, _rcpt = channels.attempts[0]
    assert ctx.idempotency_key.startswith(attention_prefix)
    assert (ctx.channel, ctx.target, ctx.mode) == ('feishu', 'ou_user_synthetic', 'proactive')
    assert f'模型原文（未经核验）：「{_LIVE_PROSE}」' in env.content
    assert env.content.count('BACKGROUND_RECEIPT_CONTRACT_INVALID') == 1
    rows = [row for tid in {thread.thread_id, run['thread_id']} for row in store.messages.recent(tid, limit=0)]
    assert rows and not any(_LIVE_PROSE in row.content for row in rows)
    assert not any(dict(row.metadata or {}).get('public_receipt') for row in rows)
