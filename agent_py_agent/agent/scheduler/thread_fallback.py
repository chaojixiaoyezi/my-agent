# LLM: 只允许原认证目标或带版本通知接管支持缺失来源兜底；不寻找最近会话、不复制源历史或扩大owner。
# 模块用途: 为显式通知任务解析独立执行线程，并保持原投递和认证门；会话丢失时只凭本监控已冻结的地址重开原聊天。
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from types import SimpleNamespace

from ..conversation.channels import (
    LOCAL_PRIVATE_CHANNELS,
    PROACTIVE_PUSH_CHANNELS,
    binding_delivery_target,
)
from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY, ensure_execution_thread
from ..conversation.task_resources import _no_execution
from ..runtime_errors import DataCorruptionError
from .delivery_policy import (
    ScheduleDeliveryTargetUnauthorized,
    _repository_delivery_agent,
    available_delivery_targets,
    validate_delivery_targets,
)
from .monitor_attention import origin_problem, reports_to_chat

logger = logging.getLogger(__name__)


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
    thread, error = store.threads.load_report(thread_id)
    if error and error.get('error_type') != 'FileNotFoundError':
        if error.get('category') == 'io':
            raise BlockingIOError('定时提醒会话暂时无法读取')
        raise DataCorruptionError('定时提醒会话不可读取')
    return thread


def creator_pause_route(repository, store, job):
    """暂停决定只送给原创建者，不跟随结果订阅、通知接管或群里的最新发言者。"""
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
    from ..conversation.execution_threads import execution_origin_thread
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


# 函数用途: 全部会话都丢失时，仅给核实过的原创建人送故障说明。唤醒需要线程，但不能为提醒虚构聊天绑定。
def creator_notice_route(agent, job):
    from ..conversation.models import ConversationThread
    from ..conversation.unbound_thread_store import ensure_unbound_thread
    from ..user_space.home_layout import home_paths
    from ..user_space.identity_store import lookup_provider_identity_report

    home = agent.home_paths
    creator = job.get('creator')
    channel = home.owner_provider
    if (not origin_problem(job) or channel not in PROACTIVE_PUSH_CHANNELS or not creator
            or creator.get('channel') != channel or not creator.get('actor_id')
            or job['owner'] != {'id': home.owner_id, 'provider': channel, 'kind': home.owner_kind}):
        return None
    subject = home.owner_id.rsplit('/', 1)[-1]
    if home.owner_kind == 'user' and creator['actor_id'] != subject:
        return None
    lookup = lookup_provider_identity_report(home_paths(home.root), provider=channel, provider_subject_id=subject)
    record = lookup.record
    if (lookup.load_errors or record is None or record.owner_kind != home.owner_kind
            or home.root / record.owner_home != home.owner_home_dir):
        return None
    identity = {'thread_kind': 'scheduled', 'scheduler_job_id': job['job_id']}
    seed = ConversationThread(thread_id='scheduler-attention-' + job['job_id'], owner_id=home.owner_id,
        owner_home=str(home.owner_home_dir), canonical_user_id=home.owner_id, metadata=identity,
        created_at=job['created_at'], updated_at=job['updated_at'])
    thread = ensure_unbound_thread(agent.conversation_store.threads, seed, identity=identity)
    return thread, channel, creator['actor_id']


# 函数用途: 先核本轮已冻结的地址，尚未冻结才读同一监控的最后一份来源记录。
def _binding(repo, job, run):
    proof = run
    if run.get('execution_context') is None:
        history, errors = repo.history(job_id=job['job_id'])
        if history and not errors and all(row.get('execution_context') is None for row in history):
            # 连续未开工的轮次可能占满最近一页，按状态索引直取最后一次完成的原记录，不翻页。
            history, errors = repo.history(job_id=job['job_id'], statuses=('done',), limit=1)
        proof = next((row for row in history if row.get('execution_context') is not None), None)
        if errors or proof is None:
            raise KeyError('监控没有可核验的原聊天记录')
    context = proof['execution_context']
    if (not isinstance(context, dict) or not reports_to_chat(proof)
            or context.get('origin_thread_id') != run['origin_thread_id']
            or any(proof.get(key) != run.get(key) for key in (
                'owner', 'creator', 'job_id', 'source_task_id', 'source_thread_id', 'origin_thread_id'))
            or proof.get('thread_fallback') or context.get('origin_migration')):
        raise KeyError('监控冻结来源不一致')
    rows = context.get('origin_bindings')
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise KeyError('监控没有唯一的原聊天')
    row = rows[0]
    fields = ('channel', 'channel_conversation_id', 'channel_user_id', 'canonical_user_id')
    if (row.get('thread_id') != run['origin_thread_id']
            or any(not isinstance(row.get(k), str) or '\x1f' in row[k] or row[k] != row[k].strip() for k in fields)
            or not row['channel'] or not (row['channel_conversation_id'] or row['channel_user_id'])):
        raise KeyError('监控冻结的聊天地址无效')
    return {k: row[k] for k in fields}


# 函数用途: 私聊核本人，群话题核原群，管理员的外部地址仍须有有效绑定。
def _verify_owner(home, run, address):
    from ..user_space.admin_channel_identity import find_admin_channel_identity
    from ..user_space.home_layout import home_paths
    from ..user_space.identity_store import lookup_provider_identity_report

    channel = address['channel']
    actor = address['channel_user_id']
    if run['owner'] != {'id': home.owner_id, 'provider': home.owner_provider, 'kind': home.owner_kind}:
        raise KeyError('监控所属目录不一致')
    if channel in LOCAL_PRIVATE_CHANNELS:
        if home.owner_provider != 'local' or run.get('creator') not in (None, {'local': True}):
            raise KeyError('本机会话的所属用户不一致')
        return
    if not actor or run.get('creator') != {'channel': channel, 'actor_id': actor}:
        raise KeyError('监控创建人和原聊天不一致')
    if home.owner_provider == 'local' and home.owner_kind == 'main':
        if find_admin_channel_identity(home.root, channel, actor) is None:
            raise KeyError('原管理员绑定已失效')
        return
    group = home.owner_kind == 'group'
    subject = binding_delivery_target(channel, actor, address['channel_conversation_id'], group=group)
    if channel != home.owner_provider or not subject:
        raise KeyError('监控渠道与所属用户不一致')
    lookup = lookup_provider_identity_report(home_paths(home.root), provider=channel, provider_subject_id=subject)
    record = lookup.record
    if lookup.load_errors or (record is None and subject != home.owner_id.split('/')[-1]) or (
            record is not None and (home.root / record.owner_home != home.owner_home_dir
                                    or record.owner_kind != home.owner_kind)):
        raise KeyError('原聊天与当前身份登记不一致')


# 函数用途: 坏掉的正文交给普通建档入口隔离；未发表的会话、前驱出错或暂时读不到都不能当成丢失。
def _read_thread(threads, identifier):
    from ..user_space import kept_files

    row, error = threads.load_report_uncached(identifier)
    if error:
        if error.get('thread_id') == identifier and error['error_type'] in ('JSONDecodeError', 'UnicodeDecodeError'):
            logger.warning('SCHEDULER_CHAT_UNREADABLE thread=%s path=%s error=%s',
                           identifier, error['path'], error['error_type'])
            return None
        raise KeyError('监控会话读取失败')
    if row is None:
        path = threads.storage.thread_path(identifier)
        if kept_files.active_ref(path) is not None and kept_files.exists(path):
            raise KeyError('监控会话尚未发表')
    return row


# 函数用途: 只补缺失的那一行，保留下来的来源和执行会话都要与冻结记录一致。
def _open_threads(agent, job, address):
    threads = agent.conversation_store.threads
    home = agent.home_paths
    owner = {'owner_id': home.owner_id, 'owner_home': str(home.owner_home_dir)}
    source_id, plan_id = job['source_thread_id'], job['thread_id']
    binding = {'channel': address['channel'], 'actor_id': address['channel_user_id'],
               'conversation_id': address['channel_conversation_id']}

    # 函数用途: 首次建档的锁内也核一次，不能借现有索引把别人的线程改绑过来。
    def validate(thread):
        if (thread.owner_id != home.owner_id or thread.owner_home != owner['owner_home']
                or EXECUTION_ORIGIN_KEY in thread.metadata
                or not any(all(getattr(row, k) == v for k, v in address.items()) for row in thread.channel_bindings)):
            raise KeyError('原聊天的当前绑定不一致')

    source = _read_thread(threads, source_id)
    if source is not None:
        validate(source)
    if plan_id != source_id:
        plan = _read_thread(threads, plan_id)
        if plan is not None:
            reference = plan.metadata.get(EXECUTION_ORIGIN_KEY)
            if (source is not None or plan.owner_id != home.owner_id or plan.owner_home != owner['owner_home']
                    or plan.channel_bindings or not isinstance(reference, dict)
                    or not reference.get('operation_key') or reference['operation_key'] not in (
                        job['source_request_id'], job['job_id'])
                    or reference != {'kind': 'scheduled', 'binding': binding,
                        'source_thread_id': source_id, 'operation_key': reference['operation_key']}):
                raise KeyError('监控执行会话与冻结来源不一致')
    if source is None:
        source = threads.get_or_create({**owner, **address}, validate_existing=validate)
    if plan_id == source_id:
        return source, source.thread_id
    # 重新建档用计划编号标识本次宿主操作，不冒用创建时的请求。
    plan = ensure_execution_thread(agent, source.thread_id, job['job_id'], kind='scheduled', source_binding=binding)
    return source, plan.thread_id


@dataclass(frozen=True)
class ReopenedOrigin:
    job: dict
    plan_id: str

    # 函数用途: 与原排队记录和计划同时比对，一次提交新来源、执行线程和本轮快照，不动历史或已领取的轮次。
    def publish(self, repo, run, context):
        source_id = context['origin_thread_id']
        job_id = self.job['job_id']
        with repo._mutation_scope() as (store, admission):
            if repo._queued_preparation_run(store, run['run_id'], run, self.job) is None:
                return None
            store['jobs'][job_id] = {**self.job, 'thread_id': self.plan_id, 'source_thread_id': source_id,
                                     'version': self.job['version'] + 1}
            prepared = {**run, 'source_thread_id': source_id, 'origin_thread_id': source_id, 'execution_context': context}
            if run['execution']['mode'] != 'isolated':
                prepared['thread_id'] = self.plan_id
            store['runs'][run['run_id']] = prepared
            repo._write_store_unlocked(store, admission, source_changed_job_ids=(job_id,))
        logger.warning('SCHEDULER_CHAT_REOPENED job=%s old=%s new=%s', job_id, run['origin_thread_id'], source_id)
        return prepared


# 函数用途: 换会话只动还没发出唤醒、没人领取的这一轮。
def _never_published(run):
    return run['status'] == 'queued' and _no_execution(run) and not any(
        run.get(k) for k in ('wake_signal_id', 'claim_epoch', 'claim_id', 'claimed_at', 'dispatch_admitted'))


def own_thread_draft(service, run, draft, admitted_job):
    """登记在聊天上的任务，每一轮在它自己的会话里跑，长任务不挡同一聊天里的其他任务；结果仍发回原聊天。

    只改这一轮，不改任务记录：退回旧版时任务和以前一样在聊天里跑。
    """
    origin, rows = draft.origin, draft.context['origin_bindings']
    # 原聊天有几个地址时，换会话会只剩一个能收到结果，这种照旧在原聊天里跑；已经冻结过来源的一轮不再挪。
    if (service.own_thread_provider is None or len(rows) != 1 or run['execution']['mode'] == 'isolated'
            or run['thread_id'] != origin.thread_id or run.get('execution_context') is not None
            or not _never_published(run)):
        return draft
    binding = {'channel': rows[0]['channel'], 'conversation_id': rows[0]['channel_conversation_id'],
               'actor_id': rows[0]['channel_user_id']}
    try:
        thread_id, first = service.own_thread_provider(origin, run['job_id'], binding=binding)
    except DataCorruptionError as exc:
        # keep: 换不成不能让任务停下，这一轮照旧在原聊天里跑，下一轮再换。
        logger.warning('SCHEDULER_JOB_OWN_THREAD_DEFERRED job=%s reason=%s', run['job_id'], exc)
        return draft
    if thread_id == origin.thread_id:
        return draft
    own = {'thread_id': thread_id}
    if first:
        logger.info('SCHEDULER_JOB_OWN_THREAD job=%s old=%s new=%s', run['job_id'], origin.thread_id, thread_id)
    # 先跑脚本的任务很少轮到模型，轮到时它的会话里多半还什么都没有，每次都提醒去哪查前几轮。
    if first or run.get('pre_script') or run.get('precheck'):
        job = service.repository.get_job(run['job_id']) if admitted_job is None else admitted_job
        own['left_chat'] = bool(job.get('last_run_at'))
    return replace(draft, own_thread=own)


# 函数用途: 只接管本人的未开工轮次，沿原入口冻结新会话，发送前仍核全部归属。
def reopened_draft(service, run, execution, admitted_job):
    from .execution import _origin_draft
    from .repository import _current_monitor_definition

    repo = service.repository
    job = repo.get_job(run['job_id']) if admitted_job is None else admitted_job
    if (not reports_to_chat(run) or run['owner'] != repo.owner or not _never_published(run)
            or not _current_monitor_definition(job, run)
            or any(job.get(k) != run.get(k) for k in ('owner', 'creator', 'job_id', 'source_thread_id', 'source_task_id'))
            or run['origin_thread_id'] != job['source_thread_id']
            or execution['mode'] != 'isolated' and run['thread_id'] != job['thread_id']):
        raise KeyError('监控与本轮来源不一致或已开工')
    try:
        agent = _repository_delivery_agent(repo)
        if agent.conversation_store.storage.root != service.conversation_store.storage.root:
            raise KeyError('监控会话不属于本工作区')
        address = _binding(repo, job, run)
        _verify_owner(agent.home_paths, run, address)
        source, plan_id = _open_threads(agent, job, address)
        draft = _origin_draft(service, run, source, execution, {**job, 'thread_id': plan_id})
        rows = draft.context['origin_bindings']
        if len(rows) != 1 or any(rows[0][k] != v for k, v in address.items()):
            raise KeyError('重开的会话不再属于原聊天')
        return replace(draft, reopened=ReopenedOrigin(job, plan_id))
    except (DataCorruptionError, ScheduleDeliveryTargetUnauthorized, ValueError) as exc:
        raise KeyError('监控无法核实原聊天') from exc
