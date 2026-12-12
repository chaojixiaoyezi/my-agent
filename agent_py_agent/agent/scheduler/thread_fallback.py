# LLM: 只允许原认证目标或带版本通知接管支持缺失来源兜底；不寻找最近会话、不复制源历史或扩大owner。
# 模块用途: 为显式通知任务解析独立执行线程，并保持原投递和认证门。
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from .delivery_policy import (
    _repository_delivery_agent,
    available_delivery_targets,
    validate_delivery_targets,
)


# LLM: owner_fields由原repository提供；所有目标重走唯一validate_delivery_targets，字符串地址不构成授权。
# 函数用途: 为失去源线程的显式通知任务创建或复用同owner专用线程。
def resolve_scheduler_execution_thread(store, job, *, owner_fields):
    original_id = str(job.get('origin_thread_id') or job.get('source_thread_id') or job['thread_id'])
    original = store.threads.load(original_id)
    if original is not None:
        if ((original.owner_id and original.owner_id != owner_fields['owner_id'])
                or (original.owner_home and original.owner_home != owner_fields['owner_home'])):
            raise KeyError('定时来源owner不匹配')
        return original.thread_id, None
    repository = SimpleNamespace(owner=job['owner'], conversation_store=store,
        quota_enforcer=SimpleNamespace(owner_root=owner_fields['owner_home']))
    agent = _repository_delivery_agent(repository)
    agent = SimpleNamespace(home_paths=agent.home_paths, conversation_store=store)
    if (job['owner'] != repository.owner or agent.home_paths.owner_id != owner_fields['owner_id']
            or str(agent.home_paths.owner_home_dir) != owner_fields['owner_home']):
        raise KeyError('定时来源owner不匹配')
    policy = validate_delivery_targets(agent, job.get('delivery'))
    if not policy.get('targets') and job.get('notification_binding') is None:
        raise KeyError('定时来源会话不可用')
    rows = {row['binding_id']: row for row in available_delivery_targets(agent)}
    selected = [rows[spec['binding_id']] for spec in policy.get('targets', [])
        if spec.get('target_kind') == 'channel_binding' and rows[spec['binding_id']]['channel'] == 'feishu'
        and (rows[spec['binding_id']]['chat_id'] or rows[spec['binding_id']]['account_id'])]
    notification = job.get('notification_binding')
    if notification is not None:
        from .notification_binding import bound_notification_thread
        bound_notification_thread(agent, notification,
            follow_latest_channel_session=policy.get('follow_latest_channel_session', True))
    if not selected and notification is None:
        raise KeyError('定时来源会话不可用')
    thread = store.threads.get_or_create({'channel': 'scheduler',
        'channel_conversation_id': f"scheduler-job:{job['job_id']}",
        'canonical_user_id': owner_fields['owner_id'], 'owner_id': owner_fields['owner_id'],
        'owner_home': owner_fields['owner_home'], 'title': job['name']})
    if thread.owner_id != owner_fields['owner_id'] or thread.owner_home != owner_fields['owner_home']:
        raise KeyError('定时兜底线程owner不匹配')
    return thread.thread_id, {'reason': 'source_thread_unavailable', 'original_thread_id': original_id,
        'fallback_thread_id': thread.thread_id}


# LLM: 仅选择已验证的显式目标作为运输入口，后续多线发送仍逐目标重验；没有来源猜测或新地址。
# 函数用途: 解析兜底任务的初始投递线程，不把scheduler通道当飞书目标。
def fallback_delivery_thread(agent, run, *, channel=''):
    policy = validate_delivery_targets(agent, run.get('delivery'))
    rows = {row['binding_id']: row for row in available_delivery_targets(agent)}
    for spec in policy.get('targets', []):
        if spec.get('target_kind') != 'channel_binding':
            continue
        row = rows[spec['binding_id']]
        if channel in {'', 'scheduler', 'internal'} or row['channel'] == channel:
            thread = agent.conversation_store.threads.require(row['thread_id'])
            bindings = tuple(binding for binding in thread.channel_bindings if binding.channel == row['channel']
                             and binding.channel_user_id == row['account_id'] and binding.channel_conversation_id == row['chat_id'])
            if not bindings:
                raise KeyError('定时显式投递绑定已变化')
            return replace(thread, channel_bindings=bindings)
    raise KeyError('定时显式投递目标不可用')


def load_attention_thread(store, thread_id):
    from ..runtime_errors import DataCorruptionError
    thread, error = store.threads.load_report(thread_id)
    if error and error.get('error_type') != 'FileNotFoundError':
        if error.get('category') == 'io':
            raise BlockingIOError('定时提醒会话暂时无法读取')
        raise DataCorruptionError('定时提醒会话不可读取')
    return thread


def creator_pause_route(repository, store, job):
    """暂停决定只送给原创建者，不跟随结果订阅、通知接管或群里的最新发言者。"""
    from ..conversation.channels import LOCAL_PRIVATE_CHANNELS, PROACTIVE_PUSH_CHANNELS
    from ..runtime_errors import DataCorruptionError

    try:
        thread = load_attention_thread(store, job.get('source_thread_id') or job['thread_id'])
    except DataCorruptionError:
        return None
    if (thread is None or job['owner'] != repository.owner or thread.owner_id != repository.owner['id']
            or thread.owner_home != str(repository.quota_enforcer.owner_root)):
        return None
    creator = job.get('creator') or {}
    channel, actor_id = creator.get('channel'), creator.get('actor_id')
    if creator == {'local': True} or channel in LOCAL_PRIVATE_CHANNELS:
        if any(row.channel in LOCAL_PRIVATE_CHANNELS for row in thread.channel_bindings):
            return thread, 'internal', thread.thread_id
    elif channel in PROACTIVE_PUSH_CHANNELS and actor_id:
        group = repository.owner['kind'] == 'group'
        # 群来源的绑定可能已换发言人，只向冻结的创建人发不含群内容的提醒。
        if any(row.channel == channel and (
                row.channel_conversation_id == repository.owner['id'].split('/')[-1] if group
                else row.channel_user_id == actor_id) for row in thread.channel_bindings):
            return thread, channel, actor_id
    return None


def attention_delivery_thread(repository, store, job, *, prefer_notification=False):
    """提醒走原作业会话；缺失时沿原定时认证目标确定投递会话。"""
    from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY, execution_origin_thread
    from ..runtime_errors import DataCorruptionError
    from .repository import _thaw_store_payload

    try:
        notification = _thaw_store_payload(job.get('notification_binding'))
        thread = None if notification and prefer_notification else load_attention_thread(store, job['thread_id'])
        if thread is not None:
            origin = thread.metadata.get(EXECUTION_ORIGIN_KEY)
            if origin is None:
                return thread
            if not isinstance(origin, dict) or not isinstance(origin.get('source_thread_id'), str):
                return None
            # 来源已删才允许走原认证兜底；内容损坏或来源绑定不符则无路由。
            source = load_attention_thread(store, origin['source_thread_id'])
            if source is not None:
                execution_origin_thread(lambda _thread_id: source, thread)
                return thread
        # 看门狗读取不可变快照，认证入口要求与已持久化策略相同的 JSON 容器。
        delivery = _thaw_store_payload(job.get('delivery')) or {}
        if notification is None and not delivery.get('targets'):
            return None
        agent = _repository_delivery_agent(repository)
        if notification is None:
            return fallback_delivery_thread(agent, {'delivery': delivery}, channel='feishu')
        from .notification_binding import bound_notification_thread

        if load_attention_thread(store, notification['source_thread_id']) is None:
            return None
        target = bound_notification_thread(agent, notification,
            follow_latest_channel_session=delivery.get('follow_latest_channel_session', True))
        binding = notification['binding']
        selected = tuple(row for row in target.channel_bindings if row.channel == binding['channel']
                         and row.channel_user_id == binding['actor_id'] and row.channel_conversation_id == binding['conversation_id'])
        return replace(target, channel_bindings=selected)
    except (DataCorruptionError, KeyError, ValueError):
        return None
