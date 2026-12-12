"""固定资产失败经原冻结投递重试，不吞原错误或重新执行资产。"""
import json

import pytest

from agent_py_agent.tests.test_plan_w8_schedule_target import asset_case


# LLM: 固定脚本目标失败时 S5 修复扫描可能给来源监控会话发 asset_repair_required 唤醒（见 test_asset_candidates）；
#   本文件只验证原失败投递与重试，替身模型不具备工具能力，所以这里让修复扫描不产生任务，避免修复回合混入投递断言。
# 函数用途: 在本文件内停用 S5 修复扫描。
@pytest.fixture(autouse=True)
def _no_repair_scan(monkeypatch):
    from agent_py_agent.agent.assets import asset_candidates

    monkeypatch.setattr(asset_candidates, 'scan_owner_repairs',
                        lambda home, **_kwargs: {'scanned': 0, 'created': 0, 'woken': 0, 'closed': 0})


@pytest.fixture(autouse=True)
def _verified_im_owner(tmp_path):
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
    bind_admin_channel_identity(tmp_path / 'home', 'feishu', 'synthetic')


# LLM: PA（01f1a9234）起监控提醒另走 monitor-attention:<job>:<notice> 键发到来源会话，与本轮冻结结果投递
#   （background-wake:<wake>）互不替代；本文件的次数断言只数本轮结果投递，提醒单独核对。
# 函数用途: 把渠道尝试拆成本轮结果投递与监控提醒两组。
def _split_attempts(channel):
    results = [row for row in channel.attempts if row[0].idempotency_key.startswith('background-wake:')]
    notices = [row for row in channel.attempts if row[0].idempotency_key.startswith('monitor-attention:')]
    assert len(results) + len(notices) == len(channel.attempts)
    return results, notices


# LLM: 本文件的失败脚本在测试沙箱里结果未确认（TOOL_OPERATION_OUTCOME_UNKNOWN）；PA 为此另发一条待裁决提醒
#   （即使 delivery.mode=none 也发到来源会话），同一提醒键、未送达时留待重试，点名本轮运行并给出 /schedule settle。
# 函数用途: 核对监控提醒恰是本轮的一条未确认提醒。
def _assert_uncertain_notice(notices, run_id):
    assert notices and len({row[0].idempotency_key for row in notices}) == 1
    assert all(run_id in row[1].content and '重做一次' in row[1].content and '/schedule' not in row[1].content for row in notices)


def test_failed_target_notifies_once_and_retry_preserves_failure(tmp_path, monkeypatch):
    case = asset_case(tmp_path, 'script', origin_channel='feishu', delivery={'mode': 'origin'},
                      script_code='raise RuntimeError("synthetic-target-failure")')
    from agent_py_agent.agent.workflows import ScriptRunner
    calls = []
    original_run = ScriptRunner.run_script
    def run(self, *args, **kwargs):
        calls.append(args[0] if args else kwargs.get('script_id'))
        return original_run(self, *args, **kwargs)
    monkeypatch.setattr(ScriptRunner, 'run_script', run)
    channel = case.scheduler.runtime.channels
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    run = case.agent.scheduler_repository.queued_runs(now=1000)[0]
    case.scheduler.tick(now=1001)
    attempts, notices = _split_attempts(channel)
    # MN P-1（2026-12-09 真机 l1）：失败轮次不再贴本轮原始结果，来源会话只收监控提醒（每个事件一条）；本轮按内部结果收口，
    #   没有冻结待重投的结果。原 P1-1 的"拒收后同键重投"由提醒承担：拒收的提醒留在 attention（/status 可见），同键重发。
    assert attempts == []
    _assert_uncertain_notice(notices, run['run_id'])
    assert case.agent.scheduler_repository.get_active_run(run['run_id']) is None
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and [(row['run_id'], row['delivery_status']) for row in rows] == [(run['run_id'], 'suppressed')]
    outcome = rows[0]['target_outcome']
    assert outcome['status'] == 'failed'
    code = outcome['error_code']
    assert code and not code.startswith('SCHEDULED_TASK_') and rows[0]['error_code'] == code
    assert not [x for x in case.agent.conversation_store.wakes.pending() if x.root_task_id == run['run_id']]
    job_id = run['job_id']
    held = case.agent.scheduler_repository.get_job(job_id)['attention']['notices']
    assert [(item['status'], item['attempts']) for item in held] == [('pending', 1)], held
    original = notices[0][0].idempotency_key
    channel.status = 'sent'
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    flush_attention(case.agent, job_id, now=held[0]['retry_at']-1)
    assert len(_split_attempts(channel)[1]) == 1
    flush_attention(case.agent, job_id, now=held[0]['retry_at'])
    attempts, notices = _split_attempts(channel)
    assert attempts == [] and [row[0].idempotency_key for row in notices] == [original, original]
    assert case.agent.scheduler_repository.get_job(job_id)['attention']['notices'] == []
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and len(rows) == 1, rows
    assert rows[0]['status'] == 'failed' and rows[0]['error_code'] == code
    assert case.agent.backend.prompts == []
    assert len(calls) == 1
    assert 'synthetic-target-failure' in json.dumps(rows[0]['structured_result'])


@pytest.mark.parametrize('delivery_mode', ['none', 'origin'])
def test_failed_target_no_delivery_or_cancelled_retry_does_not_send(tmp_path, delivery_mode):
    case = asset_case(tmp_path, origin_channel='feishu', delivery={'mode': delivery_mode},
                      script_code='raise ValueError("failure-before-notification")')
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    run = case.agent.scheduler_repository.queued_runs(now=1000)[0]
    case.scheduler.tick(now=1001)
    channel = case.scheduler.runtime.channels
    attempts, notices = _split_attempts(channel)
    _assert_uncertain_notice(notices, run['run_id'])
    # MN P-1：两种模式下失败轮次都不贴本轮结果（origin 也由监控提醒告知），也就没有可在取消后重投的冻结结果。
    assert attempts == []
    rows, _ = case.agent.scheduler_repository.history()
    assert rows[0]['status'] == 'failed'
    if delivery_mode == 'origin':
        case.agent.conversation_store.tasks.update_status({'task_id': run['run_id'], 'status': 'cancelled',
            'expected_status': 'abandoned', 'now': 1002})
        channel.status = 'sent'
        case.scheduler.tick(now=1040)
        attempts, _notices = _split_attempts(channel)
        assert attempts == []


def test_failed_target_initial_delivery_success_still_records_failed_execution(tmp_path):
    case = asset_case(tmp_path, origin_channel='feishu', delivery={'mode': 'origin'},
                      script_code='raise RuntimeError("initial-failure")')
    case.scheduler.runtime.channels.status = 'sent'
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and len(rows) == 1
    # MN P-1：失败照记，本轮结果按内部收口（suppressed）；渠道可用时用户收到的是那一条未确认提醒。
    assert rows[0]['status'] == 'failed' and rows[0]['delivery_status'] == 'suppressed'
    assert rows[0]['error_code'] == rows[0]['target_outcome']['error_code']
    attempts, notices = _split_attempts(case.scheduler.runtime.channels)
    assert attempts == []
    _assert_uncertain_notice(notices, rows[0]['run_id'])


@pytest.mark.parametrize('failure', [False, True])
@pytest.mark.parametrize('cancelled', [False, True])
def test_saved_target_result_before_freeze_recovers_without_execution(tmp_path, monkeypatch, failure, cancelled):
    from agent_py_agent.agent.scheduler import execution
    from agent_py_agent.agent.workflows import ScriptRunner
    case = asset_case(tmp_path, origin_channel='feishu', delivery={'mode': 'origin'},
        script_code='raise RuntimeError("saved-failure")' if failure else None)
    calls = []
    original_run = ScriptRunner.run_script
    def run(self, *args, **kwargs):
        calls.append(1)
        return original_run(self, *args, **kwargs)
    monkeypatch.setattr(ScriptRunner, 'run_script', run)
    commit = execution._commit_target_result
    attempts = []
    def fail_before_freeze(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError('simulated process exit before frozen delivery')
        return commit(*args, **kwargs)
    monkeypatch.setattr(execution, '_commit_target_result', fail_before_freeze)
    case.scheduler.runtime.channels.status = 'sent'
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    run_id = case.agent.scheduler_repository.queued_runs(now=1000)[0]['run_id']
    with pytest.raises(OSError, match='simulated process exit'):
        case.scheduler.tick(now=1001)
    assert len(calls) == 1 and case.scheduler.runtime.channels.attempts == []
    case.scheduler.tick(now=1002)
    assert len(attempts) == 1  # 原 wake attempt 退避期内不热循环。
    if cancelled:
        task = case.agent.conversation_store.tasks.load(run_id)
        case.agent.conversation_store.tasks.update_status({'task_id': run_id, 'status': 'cancelled',
            'expected_status': task.status, 'now': 1002})
    case.scheduler.tick(now=1040)
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and len(rows) == 1, (case.agent.scheduler_repository.get_active_run(run_id), case.agent.conversation_store.wakes.pending(), attempts)
    assert rows[0]['status'] == ('cancelled' if cancelled else 'failed' if failure else 'done'), rows[0]
    # MN P-1：失败轮次的结果按内部收口（由监控提醒告知），只有成功轮次在 always 下照常发本轮结果。
    assert rows[0]['delivery_status'] == ('suppressed' if cancelled or failure else 'sent')
    attempts, notices = _split_attempts(case.scheduler.runtime.channels)
    assert len(calls) == 1 and len(attempts) == (0 if cancelled or failure else 1)
    if failure and not cancelled:
        _assert_uncertain_notice(notices, run_id)
    else:
        assert notices == []


@pytest.mark.parametrize('output', ['plain tool rejection', ''])
def test_non_json_failure_preserves_original_error(tmp_path, monkeypatch, output):
    from types import SimpleNamespace

    from agent_py_agent.agent.scheduler import execution
    case = asset_case(tmp_path)
    monkeypatch.setattr(execution, '_execute_target_tool', lambda *args, **kwargs:
        (SimpleNamespace(result=SimpleNamespace(ok=False, error_code='EXACT_TOOL_REJECTION', details={})), output))
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and len(rows) == 1
    assert rows[0]['status'] == 'failed'
    assert rows[0]['error_code'] == 'EXACT_TOOL_REJECTION'
    assert rows[0]['structured_result'] == output


def test_success_business_field_is_preserved(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.scheduler import execution
    case = asset_case(tmp_path)
    payload = {'scheduler_execution_result': {'business': 'owned'}, 'value': 7}
    monkeypatch.setattr(execution, '_execute_target_tool', lambda *args, **kwargs:
        (SimpleNamespace(result=SimpleNamespace(ok=True, error_code='')), json.dumps(payload)))
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and rows[0]['structured_result'] == payload


def test_failure_delivery_rejects_cross_thread_and_forged_wake(tmp_path, monkeypatch):
    from copy import deepcopy

    from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest
    from agent_py_agent.agent.scheduler import execution
    from agent_py_agent.agent.scheduler.execution import scheduled_target_failure

    case = asset_case(tmp_path, origin_channel='feishu', delivery={'mode': 'origin'},
        script_code='raise RuntimeError("scope-failure")')
    # MN P-1 起失败结果不再冻结待重投，唤醒随本轮收口；让进程在保存失败事实后、投递前退出，留下同一唤醒来核对伪造。
    def exit_before_delivery(*_args, **_kwargs):
        raise OSError('simulated process exit before delivery')
    monkeypatch.setattr(execution, '_commit_target_result', exit_before_delivery)
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    run = case.agent.scheduler_repository.queued_runs(now=1000)[0]
    with pytest.raises(OSError, match='simulated process exit'):
        case.scheduler.tick(now=1001)
    wake = case.agent.conversation_store.wakes.pending_one(run['wake_signal_id']).to_dict()
    request = BackgroundRunRequest(thread_id=run['thread_id'], task_id=run['run_id'],
        reason='scheduled_job_due', wake_signal=wake)
    assert scheduled_target_failure(case.agent, request) is not None
    for field, value in [('thread_id', 'other-thread'), ('wake_signal_id', 'other-wake'),
                         ('root_task_id', 'other-task')]:
        forged = deepcopy(wake)
        forged[field] = value
        request = BackgroundRunRequest(thread_id=run['thread_id'], task_id=run['run_id'],
            reason='scheduled_job_due', wake_signal=forged)
        assert scheduled_target_failure(case.agent, request) is None
    request = BackgroundRunRequest(thread_id='other-thread', task_id=run['run_id'],
        reason='scheduled_job_due', wake_signal=wake)
    assert scheduled_target_failure(case.agent, request) is None
