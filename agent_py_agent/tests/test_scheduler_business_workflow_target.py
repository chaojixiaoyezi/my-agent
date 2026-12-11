"""本地会话固定脚本定时目标失败提醒与独立执行来源绑定校验。"""
from dataclasses import replace

import pytest

from agent_py_agent.tests.test_plan_w8_schedule_target import asset_case


@pytest.mark.parametrize('channel', ['chat', 'tui'])
def test_failed_target_appends_original_local_chat_with_real_delivery(tmp_path, channel):
    from agent_py_agent.agent.delivery.registry import ChannelAdapterRegistry
    from agent_py_agent.agent.delivery.service import DeliveryService
    case = asset_case(tmp_path, origin_channel=channel, delivery={'mode': 'origin'},
        script_code='raise RuntimeError("local-failure-notice")')
    delivery = DeliveryService(ChannelAdapterRegistry())
    case.agent.delivery_service = delivery
    case.scheduler.runtime.channels = delivery
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    run = case.agent.scheduler_repository.queued_runs(now=1000)[0]
    case.scheduler.tick(now=1001)
    rows, errors = case.agent.scheduler_repository.history()
    assert not errors and rows[0]['status'] == 'failed'
    source = case.agent.conversation_store.messages.recent(run['origin_thread_id'], limit=20)
    execution = case.agent.conversation_store.messages.recent(rows[0]['thread_id'], limit=20)
    # PA：未声明 effects 的脚本已开始后失败 = 结果未确认；来源会话里恰好一条 uncertain 提醒（/schedule settle 决定，不自动重做）。
    #   MN P-1（2026-12-09 真机 l1）：原先另贴一条本轮原始工具回执（JSON），与提醒讲同一件事且同因每轮重贴；
    #   现在一个事件只发这一条人话提醒，原始结果只留在执行历史。本地路由与飞书走同一提醒合同（2cb0814df 起本地提醒写入来源会话）。
    notices = [message for message in source if message.metadata.get('monitor_attention_notice')]
    results = [message for message in source if not message.metadata.get('monitor_attention_notice')]
    assert results == [], (rows[0], source, execution)
    assert 'local-failure-notice' in str(rows[0]['response'])
    assert [message.metadata['monitor_attention_notice']['event'] for message in notices] == ['uncertain']
    assert notices[0].role == 'assistant' and '重做一次' in notices[0].content and '/schedule' not in notices[0].content
    assert '{"' not in notices[0].content and 'TOOL_OPERATION_OUTCOME_UNKNOWN' not in notices[0].content
    if rows[0]['thread_id'] != run['origin_thread_id']:
        assert not execution






def test_local_isolated_source_keeps_frozen_binding_without_creating_im_actor(tmp_path):
    from dataclasses import asdict
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.execution_threads import EXECUTION_ORIGIN_KEY
    from agent_py_agent.agent.gateway_parts.business_api import _model_business_actor
    from agent_py_agent.agent.scheduler.execution_policy import (
        scheduled_execution_metadata,
        scheduled_run_actor,
    )

    case = asset_case(tmp_path, origin_channel='chat')
    store = case.agent.conversation_store
    origin = store.threads.require(case.job['thread_id'])
    binding = origin.channel_bindings[0]
    run = {'run_id': 'srun-local-origin', 'origin_thread_id': origin.thread_id,
           'creator': {'local': True}, 'owner': case.job['owner'],
           'execution_context': {'origin_thread_id': origin.thread_id, 'origin_bindings': [asdict(binding)]}}
    store.threads.write(replace(origin, channel_bindings=(
        replace(binding, channel_user_id='later-user', channel_conversation_id='later-chat'), binding)))
    assert scheduled_run_actor(case.agent.scheduler_service, run) is None
    metadata = scheduled_execution_metadata(case.agent.scheduler_service, run)
    isolated = replace(origin, thread_id='thread-local-isolated', channel_bindings=(), metadata=metadata)
    store.threads.write(isolated)
    host = SimpleNamespace(conversation_store=store, home_paths=case.agent.home_paths,
        _current_run_params=RunParams(request_id=run['run_id'],
            task_attributes={'conversation_thread_id': isolated.thread_id}))
    actor = _model_business_actor(host)
    assert actor.source_thread_id == origin.thread_id
    assert actor.actor_id == binding.channel_user_id
    assert actor.conversation_id == binding.channel_conversation_id
    assert metadata[EXECUTION_ORIGIN_KEY]['operation_key'] == run['run_id']
    run['execution_context']['origin_bindings'][0]['channel_user_id'] = 'forged'
    from agent_py_agent.agent.conversation.host_actor import HostActorError
    with pytest.raises(HostActorError, match='身份冲突'):
        scheduled_execution_metadata(case.agent.scheduler_service, run)


