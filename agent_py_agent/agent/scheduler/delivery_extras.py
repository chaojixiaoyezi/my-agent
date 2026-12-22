# LLM: 旧版本的 normalize_delivery 拒绝未知字段，会把整个监控判坏；所以加急和另行通知不写进 job/run.delivery，而是放在旁边的
#   delivery_extras，旧版本忽略它，照常执行并通知原目标。这里只存 union_id 和称呼，手机号、邮箱不落盘、不进错误文字。
# 模块用途: 监控通知的加急方式与通知机器人名单：工具参数校验、找人、能不能加急的检查，以及给人和模型看的说明。
from __future__ import annotations

import re

from ..contracts.delivery_schema import DELIVERY_EXTRA_FIELDS
from ..conversation.channels import URGENT_KINDS, supports_transcript_delivery
from ..delivery.registry import NOTIFY_CHANNEL
from .delivery_policy import available_delivery_targets, verified_target_row
from .schedule import ScheduleValidationError

_KIND_TEXT = {'app': '应用内', 'sms': '短信', 'phone': '电话'}


def urgent_text(kinds) -> str:
    """把加急方式写成一句人话，例如“短信、电话加急”。"""
    return '、'.join(_KIND_TEXT[kind] for kind in kinds) + '加急'


def extras_from_params(params) -> dict:
    """取出这次显式给出的加急与通知名单；delivery 和它的别名 delivery_policy 给得不一样时拒绝。"""
    given = [{key: raw[key] for key in DELIVERY_EXTRA_FIELDS if key in raw}
             for raw in (params.get('delivery'), params.get('delivery_policy')) if isinstance(raw, dict)]
    if any(value != given[0] for value in given):
        raise ScheduleValidationError('通知策略参数互相冲突')
    return given[0] if given else {}


# LLM: 没提到的设置保持不变，网页等只改 mode/targets 的入口不会悄悄丢掉电话加急；取消必须明确写空列表。
#   会查通讯录（联网），调用方必须在群策略锁和写账事务之外调用；能不能加急另由 require_ringable 核对。
# 函数用途: 把这次给出的加急与通知名单并进原设置，返回要保存的 delivery_extras；有任何一项做不到就拒绝。
def merged_extras(agent, given, current) -> dict:
    extras = dict(current or {})
    if 'urgent' in given:
        extras['urgent'] = _urgent_kinds(given['urgent'], 'delivery.urgent')
    if 'urgent_on_failure' in given:
        if type(given['urgent_on_failure']) is not bool:
            raise ScheduleValidationError('delivery.urgent_on_failure 必须是 true 或 false。')
        extras['urgent_on_failure'] = given['urgent_on_failure']
    if 'notify' in given:
        extras['notify'] = _merged_notify(agent, given['notify'], extras.get('notify') or {})
    if not extras.get('urgent'):
        if given.get('urgent_on_failure'):
            raise ScheduleValidationError('urgent_on_failure 是让监控失败的提醒也加急，需要同时填 delivery.urgent，例如 ["phone"]。')
        extras.pop('urgent_on_failure', None)
    return {key: extras[key] for key in DELIVERY_EXTRA_FIELDS if extras.get(key)}


def _urgent_kinds(raw, field) -> list[str]:
    if not isinstance(raw, list) or any(kind not in URGENT_KINDS for kind in raw):
        raise ScheduleValidationError(
            f'{field} 只能填 app（应用内）、sms（短信）、phone（电话）组成的列表，例如 ["phone"]；取消加急填 []。')
    return [kind for kind in URGENT_KINDS if kind in raw]


def _merged_notify(agent, raw, current):
    if raw is None or raw == {'people': []}:
        return None
    if current and raw == _visible_notify(current):
        return current  # 页面把读到的设置原样写回：没有改动，不查人也不重新要使用权。
    if not isinstance(raw, dict) or not raw or set(raw) - {'people', 'urgent'}:
        raise ScheduleValidationError(
            'delivery.notify 只有 people 和 urgent 两项，例如 {"people": ["张三", "li@example.com"], "urgent": ["sms"]}；'
            '取消另行通知填 {"people": []}。')
    refs = raw.get('people', [person['label'] for person in current.get('people', ())])
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 16
            or any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
        raise ScheduleValidationError('delivery.notify.people 要写 1 到 16 个人，每项是姓名、手机号、邮箱，或 @ 当前聊天里的成员。')
    urgent = _urgent_kinds(raw['urgent'], 'delivery.notify.urgent') if 'urgent' in raw else current.get('urgent', [])
    from ..adapter import feishu_people

    allowed, reason = feishu_people.notify_access(agent)
    if not allowed:
        raise ScheduleValidationError(f'现在不能用通知机器人通知别人，设置没有保存：{reason}')
    if missing := _unsupported(agent, (NOTIFY_CHANNEL,), urgent):
        raise ScheduleValidationError(f'通知机器人不支持{urgent_text(missing)}，设置没有保存。')
    people = _people(agent, list(dict.fromkeys(ref.strip() for ref in refs)), current.get('people', ()))
    return {'people': people, **({'urgent': urgent} if urgent else {})}


# LLM: 已在名单里的人按称呼保留，不重复查询；同一个人写了两次只算一个，两个人称呼相同时加上顺序，结果才对得上。
# 函数用途: 把名单换成要保存的 union_id 和称呼；有一个人找不到就整个拒绝，并逐个说明原因。
def _people(agent, refs, current) -> list[dict]:
    from ..adapter import feishu_people

    kept = [person for person in current if person['label'] in refs]
    fresh = [ref for ref in refs if ref not in {person['label'] for person in kept}]
    found = feishu_people.resolve_people(agent, tuple(fresh)) if fresh else feishu_people.PeopleResolution()
    if found.problems:
        raise ScheduleValidationError('这些人没法用通知机器人通知，设置没有保存：' + '；'.join(
            f'{ref_text(refs, problem.ref)}：{problem.reason}' for problem in found.problems))
    rows = [*kept, *({'union_id': person.union_id, 'label': person.label} for person in found.people)]
    people = list({person['union_id']: person for person in rows}.values())
    labels = [person['label'] for person in people]
    return [{**person, 'label': f"{person['label']}（第 {position} 位）"} if labels.count(person['label']) > 1 else person
            for position, person in enumerate(people, 1)]


# LLM: 手机号、邮箱和各种编号不能进错误文字和记录；只说是第几个人，加上手机尾号或 @ 的名字。
# 函数用途: 指出名单里的某一项是谁。
def ref_text(refs, ref) -> str:
    digits = re.sub(r'\D', '', ref)
    hint = (f'（尾号 {digits[-4:]}）' if len(digits) >= 7 else '（邮箱）' if '@' in ref[1:]
            else '' if ref.startswith(('ou_', 'on_', '@ou_')) else f'（{ref}）')
    return f'第 {refs.index(ref) + 1} 个{hint}'


def _unsupported(agent, channels, kinds) -> list[str]:
    registry = agent.delivery_service.registry
    able = {kind for channel in channels if channel for kind in registry.capabilities_for(channel).urgent}
    return [kind for kind in kinds if kind not in able]


# LLM: 只看通知实际会去的渠道能不能加急，做不到就在保存前说清楚并给出可行做法；群里加急打给创建人，必须知道是谁。
#   asked 表示这次新提出加急：只留档的监控没有消息可加急，明说矛盾；只改 mode 时原设置留着，改回通知后继续有效。
# 函数用途: 确认这个监控的通知真的能按要求加急，不能就拒绝保存。
def require_ringable(agent, delivery, job, kinds, *, asked) -> None:
    if not kinds:
        return
    if delivery['mode'] in {'local', 'none'}:
        if asked:
            raise ScheduleValidationError(
                f"delivery.mode={delivery['mode']} 只留档、不发通知，没有消息可以加急，设置没有保存。要加急请填 mode=origin 发回原会话"
                '（只在有事时发就加 reply_policy=explicit）；只想通知别人请用 delivery.notify；不加急请填 urgent=[]。')
        return
    if missing := _unsupported(agent, _notice_channels(agent, delivery, job), kinds):
        raise ScheduleValidationError(
            f'这个监控的通知发到的地方不支持{urgent_text(missing)}（本机 TUI 会话不能加急），设置没有保存。'
            '可以先用 delivery_targets 查到已绑定的飞书目标，改成 mode=bound 发到飞书；'
            '或用 delivery.notify 让通知机器人通知并加急；不加急请填 urgent=[]。')
    if agent.home_paths.owner_kind == 'group' and not (job.get('creator') or {}).get('actor_id'):
        raise ScheduleValidationError('群监控的加急会打给创建人，但这个监控没有可确认的创建人，设置没有保存。请由本人在群里重新创建。')


def _notice_channels(agent, delivery, job) -> list[str]:
    """通知会发到哪些渠道，本机会话记成空串；来源会话的渠道只认它登记的绑定，绑定已经失效的目标按原规则拒绝。"""
    specs = list(delivery.get('targets') or [{'target_kind': 'origin'}])
    if delivery.get('include_origin'):
        specs.append({'target_kind': 'origin'})
    rows = {row['binding_id']: row for row in available_delivery_targets(agent)} if delivery.get('targets') else {}
    channels = []
    for spec in specs:
        if spec['target_kind'] == 'channel_binding':
            row = verified_target_row(rows, spec)
            channels.append('' if row['local'] else row['channel'])
        elif spec['target_kind'] == 'origin':
            channels.extend(_origin_channels(agent, job))
    return channels


def _origin_channels(agent, job) -> list[str]:
    if job.get('notification_binding'):
        return [job['notification_binding']['binding']['channel']]
    thread = agent.conversation_store.threads.load(job.get('source_thread_id') or job['thread_id'])
    bindings = thread.channel_bindings if thread is not None else ()
    return [binding.channel for binding in bindings if not supports_transcript_delivery(binding.channel)]


def visible_delivery(job, delivery) -> dict:
    """工具和页面看到的通知设置：把加急和名单并回 delivery，名单只给称呼，不给编号。"""
    extras = job.get('delivery_extras') or {}
    shown = {key: extras[key] for key in ('urgent', 'urgent_on_failure') if key in extras}
    return {**delivery, **shown, **({'notify': _visible_notify(extras['notify'])} if extras.get('notify') else {})}


def _visible_notify(notify) -> dict:
    return {**notify, 'people': [person['label'] for person in notify['people']]}


def _notify_text(notify) -> str:
    names = '、'.join(person['label'] for person in notify['people'])
    return names + (f"（{urgent_text(notify['urgent'])}）" if notify.get('urgent') else '')


def extras_text(job) -> str:
    """创建、修改和查询时给用户看的一句话；没有这些设置时为空。"""
    extras = job.get('delivery_extras')
    if not extras:
        return ''
    kinds, notify, mode = extras.get('urgent'), extras.get('notify'), job['delivery']['mode']
    silent = mode in {'local', 'none'}
    main = '本人只留档' if silent else '发回原会话' if mode == 'origin' else '发到选定的目标'
    if kinds:
        main += (f'，不加急（设置的{urgent_text(kinds)}在恢复通知后生效）' if silent else f'并{urgent_text(kinds)}'
                 + ('（打给监控创建人）' if (job.get('owner') or {}).get('kind') == 'group' else ''))
    parts = [main]
    if notify:
        parts.append(f'另用通知机器人通知 {_notify_text(notify)}')
    if kinds and not silent:
        parts.append('监控自己失败的提醒' + ('也加急' if extras.get('urgent_on_failure') else '不加急'))
    return '有结果要通知时：' + '；'.join(parts)


# LLM: 只陈述宿主会做的事，让模型不要用工具再发一遍；没有这些设置的监控一个字都不加，提示逐字节不变。
# 函数用途: 告诉本轮模型，最终回复会被怎样发出、加急和转告。
def run_extras_prompt(run) -> str:
    extras = run.get('delivery_extras')
    if not extras:
        return ''
    facts = []
    if extras.get('urgent') and run['delivery']['mode'] not in {'local', 'none'}:
        facts.append(f"由系统发出并{urgent_text(extras['urgent'])}")
    if notify := extras.get('notify'):
        facts.append(f'由通知机器人同时发给 {_notify_text(notify)}')
    if not facts:
        return ''
    return ('\n\n[本监控的通知设置] 你的最终回复会' + '，并'.join(facts)
            + '。不要再用 send_message 或 notify_people 重发同样的内容，也不要另外加急；没有需要通知的结果时按监控说明处理。')


__all__ = [
    'extras_from_params',
    'extras_text',
    'merged_extras',
    'ref_text',
    'require_ringable',
    'run_extras_prompt',
    'urgent_text',
    'visible_delivery',
]
