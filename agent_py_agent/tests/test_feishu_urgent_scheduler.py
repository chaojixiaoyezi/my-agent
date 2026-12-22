"""定时投递与告警话题里的加急：重来只取回记下的结果；落盘内容去掉加急那一项后与旧版本写的完全一样，旧版本读得动。"""
from __future__ import annotations

from dataclasses import fields, replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.agent.conversation.background_delivery import BackgroundDeliveryDependencies
from agent_py_agent.agent.conversation.channels import UrgentOutcome
from agent_py_agent.agent.delivery import (
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
    build_default_channel_registry,
)
from agent_py_agent.agent.delivery.service import ComponentDeliveryReceipt
from agent_py_agent.agent.scheduler import alert_delivery
from agent_py_agent.agent.scheduler.effect_scope import run_scheduler_delivery
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.tests._fake_feishu import fake_feishu
from agent_py_agent.tests.test_conveyor_m60_s11_and_retry_evidence import (
    SchedulerRunFinish,
    _retry_repository,
    _start_run,
)

ALARM = ReplyEnvelope('磁盘快满了', urgent=('phone', 'app'))


@pytest.fixture
def feishu(monkeypatch):
    with fake_feishu(monkeypatch) as service:
        yield service


def _service(home, **config):
    return DeliveryService(build_default_channel_registry(
        AgentConfig(my_agent_home=str(home), feishu_app_id='cli_agent', feishu_app_secret='agent-secret', **config)))


def test_a_retried_run_replays_the_receipt_with_its_urgent_outcomes_and_old_versions_can_read_it(tmp_path, feishu):
    feishu.script = {'urgent_phone': [(400, {'code': 230024})]}
    repo, job, run = _retry_repository(tmp_path / 'scheduler')
    agent, service = SimpleNamespace(scheduler_repository=repo), _service(tmp_path / 'home')

    def deliver(candidate, envelope):
        context = DeliveryContext('feishu', 'ou_zhang', task_id=candidate['run_id'],
                                  idempotency_key=f"request:{candidate['run_id']}:{envelope.content}")
        return run_scheduler_delivery(agent, context, envelope, lambda: service.deliver(context, envelope))

    first = deliver(run, ALARM)
    assert first.urgent == (UrgentOutcome('app', 'confirmed'), UrgentOutcome('phone', 'rejected', 230024, '公司的加急额度用完了'))
    deliver(run, ReplyEnvelope('普通消息'))
    terminal = repo.finish_run(run['run_id'], run['claim_id'], SchedulerRunFinish(status='failed', now=1002))

    # 旧版本用 receipt_type(content=..., **记录) 重建回执：多一个不认识的字段就会报错，所以加急结果不能混在里面。
    known = {field.name for field in fields(ComponentDeliveryReceipt)} - {'urgent', 'content'} | {'payload_digest', 'host_delivery'}
    stored = {key: row for key, row in terminal['effect_receipts'].items() if not key.endswith(':urgent')}
    assert len(stored) == 2 and all(set(row) <= known for row in stored.values())
    assert [key for key in terminal['effect_receipts'] if key.endswith(':urgent')] == [
        next(key for key in stored if key + ':urgent' in terminal['effect_receipts']) + ':urgent']

    agent.scheduler_repository = repo = SchedulerRepository(
        tmp_path / 'scheduler', owner_provider='local', owner_kind='main', owner_id='local/main')
    retry = _start_run(repo, repo.get_job(job['job_id'])['failure_streak']['retry_run_id'], 1063)
    calls = len(feishu.calls)
    assert deliver(retry, ALARM) == first
    assert deliver(retry, ReplyEnvelope('普通消息')).urgent == ()
    assert len(feishu.calls) == calls


def test_the_same_text_with_urgent_is_another_delivery_than_without(tmp_path, feishu):
    repo, _job, run = _retry_repository(tmp_path / 'scheduler')
    agent, service = SimpleNamespace(scheduler_repository=repo), _service(tmp_path / 'home')
    for index, envelope in enumerate((ReplyEnvelope('磁盘快满了'), ALARM)):
        context = DeliveryContext('feishu', 'ou_zhang', task_id=run['run_id'], idempotency_key=f'request:{index}')
        receipt = run_scheduler_delivery(agent, context, envelope, lambda: service.deliver(context, envelope))
    # 不能拿刚才没有加急的那次来顶替，否则用户要的电话就悄悄没了。
    assert [row.status for row in receipt.urgent] == ['confirmed', 'confirmed'] and len(feishu.rings()) == 2


def _topic(tmp_path, service):
    agent = SimpleNamespace(config=SimpleNamespace(im_topic_aggregation_enabled=True), home_paths=SimpleNamespace(
        owner_home_dir=service.registry.delivery_state_root.parents[1], owner_id='feishu/oc_duty', owner_kind='group'))
    request = SimpleNamespace(wake_signal={'source': 'monitor', 'event_id': 'evt-1'}, task_id='task')
    return alert_delivery._topic_delivery(BackgroundDeliveryDependencies(agent, None, service, lambda _: 'done'), request).channels


def test_an_alert_root_that_is_delivered_again_returns_its_urgent_outcomes_and_finishes_what_never_started(tmp_path, feishu, monkeypatch):
    group = {'my_agent_owner_provider': 'feishu', 'my_agent_owner_kind': 'group', 'my_agent_owner_id': 'oc_duty'}
    context = DeliveryContext('feishu', 'oc_duty', task_id='task', idempotency_key='wake-1')
    alarm = replace(ALARM, urgent_people=('ou_zhang',))

    class Killed(BaseException):
        pass

    def killed(*_args):
        raise Killed

    with monkeypatch.context() as crash:
        crash.setattr(GatewayReplyDeliveryStore, 'finish_urgent', killed)
        with pytest.raises(Killed):
            _topic(tmp_path, _service(tmp_path, **group)).deliver(context, alarm)
    assert [ring[2] for ring in feishu.rings()] == ['app']

    for _ in range(2):
        receipt = _topic(tmp_path, _service(tmp_path, **group)).deliver(context, alarm)
        assert receipt.delivery_status == 'sent'
        assert [(row.kind, row.status) for row in receipt.urgent] == [('app', 'unknown'), ('phone', 'confirmed')]
    assert [ring[1:3] for ring in feishu.rings()] == [('om_1', 'app'), ('om_1', 'phone')]
    assert len(feishu.of('send', 'reply')) == 1

    # 同一告警的后续更新是话题里的新消息，按它自己的要求加急。
    update = _topic(tmp_path, _service(tmp_path, **group)).deliver(replace(context, idempotency_key='wake-2'), replace(alarm, content='已满'))
    assert [row.status for row in update.urgent] == ['confirmed', 'confirmed'] and feishu.rings()[-1][1] == 'om_2'
