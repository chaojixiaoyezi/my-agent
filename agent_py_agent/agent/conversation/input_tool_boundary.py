# LLM: 消费真实宿主工具信封，不从文字或工具名猜等待；归档/native pair 在调用前完成，恢复沿原 input dependency/Wake。
# 模块用途: 在完整工具记录边界登记等待，携带原归档与运输确认的安全事实生成零工具回执，再让出执行等原输入事件。
from __future__ import annotations

import json
from dataclasses import replace

from ..common.json_io import read_json_object_report
from .input_dependencies import (
    _TERMINAL_INPUT_STATUSES,
    arm_input_dependency,
    input_dependency_current,
    input_dependency_path,
)

# 已确认投递目标的固定白名单映射，禁止将未校验文本或授权链接带入自然回复事实。
_CONFIRMED_DELIVERY_TARGETS = {
    ('feishu', 'current_user_bot_dm'): '已发到你和机器人的飞书私聊',
    ('feishu', 'bound_admin_bot_dm'): '已发到已绑定管理员账号与机器人的飞书私聊',
}


# LLM: 只消费executor真实input_dependency；取消可能早于工具归档，带resolution_delivery=retire的卡取消不得重新armed/发Wake或进入等待，泛用取消不变。
# 函数用途: 将已归档工具的结构化输入依赖置为可恢复，短暂保存准确输入的公开运输状态；其它工具仍按原配对记录。
def record_input_wait(agent, params, result):
    envelope = (getattr(result, 'metadata', {}) or {}).get('handler_details', {})
    dependency = envelope.get('input_dependency') if isinstance(envelope, dict) else None
    if result.ok and isinstance(dependency, dict) and dependency.get('status') == 'waiting_input':
        previous = read_json_object_report(input_dependency_path(agent, dependency['input_id']), context='task_input.replay').payload
        if (previous.get('status')=='cancelled' and previous.get('resolution_delivery')=='retire') or (previous.get('armed') and previous.get('status') != 'pending'):
            params.tool_context.append('[task-input-resolution]\n' + json.dumps({'input_id': previous['input_id'], 'status': previous['status'], 'result_refs': previous.get('result_refs', [])}))
            return
        row = arm_input_dependency(agent, dependency['input_id'])
        if row.get('status')=='cancelled' and row.get('resolution_delivery')=='retire':
            params.tool_context.append('[task-input-resolution]\n' + json.dumps({'input_id':row['input_id'],'status':row['status'],'result_refs':row.get('result_refs',[])}))
            return
        # 回执限本次表达使用，按输入身份绑定，不能把上一张的送达状态分给下一张。
        waits = params.live_archive_state.setdefault('waiting_inputs', {})
        waits[row['input_id']] = _public_request_facts(dependency)


def _public_request_facts(dependency):
    facts = {key: dependency[key] for key in ('alias', 'origin', 'access_scope', 'scope_notice')
             if isinstance(dependency.get(key), str) and dependency[key]}
    delivery = dependency.get('request_delivery')
    status = delivery.get('status') if isinstance(delivery, dict) else None
    if isinstance(status, str) and status in {'not_started', 'started', 'unknown', 'confirmed'}:
        receipt = facts['request_delivery'] = {'status': status}
        target = delivery.get('channel'), delivery.get('target_kind')
        if status == 'confirmed' and all(isinstance(item, str) for item in target) and target in _CONFIRMED_DELIVERY_TARGETS:
            receipt.update(channel=target[0], target_kind=target[1], delivered_to=_CONFIRMED_DELIVERY_TARGETS[target])
    return facts


def _reply_dependency(row, request):
    return {**request, **{key: row[key] for key in ('input_id', 'provider', 'status', 'expires_at')},
            'result_available': row['status'] == 'ready' and bool(row.get('result_refs'))}


def _input_facts(items):
    return {'input_dependency': items[0]} if len(items) == 1 else {'input_dependencies': items}


def prepare_input_wait_reply(agent, params):
    """只要本轮还有待填项，就用一轮零工具回复逐项说明真实结果。"""
    state = getattr(params, 'live_archive_state', None) or {}
    failures = state.pop('input_request_failures', [])
    items = []
    for input_id, request in state.pop('waiting_inputs', {}).items():
        row = _input_reply_row(agent, input_id)
        if row['status'] != 'pending':
            params.tool_context.append('[task-input-resolution]\n' + json.dumps({
                'input_id': row['input_id'], 'status': row['status'], 'result_refs': row.get('result_refs', []),
            }))
        elif not row.get('armed') or not input_dependency_current(agent, row):
            raise ValueError('原输入等待范围不可用')
        items.append(_reply_dependency(row, request))
    if not any(item['status'] == 'pending' for item in items):
        return False
    from ..agent_core.tool_loop.completion import turn_execution_reply_facts
    from ..agent_core.tool_loop.natural_user_reply import queue_natural_user_reply

    queue_natural_user_reply(params, kind='input_wait', facts={
        **turn_execution_reply_facts(agent, params), **_input_facts(items),
        **({'input_request_failures': failures} if failures else {}),
        'reply_is_interim': True, 'user_input_required': True,
        'task_continues_without_more_user_input': False, 'input_request_registered': True,
        'current_user_request': str(params.user_prompt or '')[:4000],
    })
    return True


# LLM: 仅沿当前表达冻结的输入和原Task refs复读，不轮询、不读取秘密、不补造Wake；旧草稿不能覆盖已发生的回调。
# 函数用途: 在表达收尾前核对必要输入，区分仍需填写、原Wake待消费、单卡退休和有证据的后继接管。
def reconcile_input_wait_reply(agent, params, response):
    from ..agent_core.tool_loop.natural_user_reply import (
        discard_pending_natural_user_reply,
        pending_natural_user_reply,
    )

    phase = pending_natural_user_reply(params)
    if not phase or phase.get('kind') not in {'input_wait', 'input_resume_pending'}:
        return 'normal', response
    facts = phase['facts']
    frozen = facts.get('input_dependencies') or [facts['input_dependency']]
    rows = [_input_reply_row(agent, item['input_id']) for item in frozen]
    for row in rows:
        if not input_dependency_current(agent, row) or (row['status'] == 'pending' and not row.get('armed')):
            raise ValueError('原输入等待范围不可用')
    items = [_reply_dependency(row, item) for row, item in zip(rows, frozen, strict=True)]
    if any(row['status'] == 'pending' for row in rows):
        return _refresh_input_reply_phase(phase, frozen, items, 'input_wait'), response

    # 同时收到填写与取消时，保留已提交输入的原唤醒，不能因另一张退休结束任务。
    row = next((item for item in rows if item.get('resolution_delivery') != 'retire'), rows[0])
    pending, thread_id = _remaining_input_reply_row(agent, row)
    if pending is not None:
        return _refresh_input_reply_phase(phase, frozen, items, 'input_wait', remaining=pending), response
    if row.get('resolution_delivery') == 'retire':
        status, reason = 'cancelled', 'TASK_INPUT_CANCELLED'
    else:
        receipt = agent.conversation_store.wakes.delivery_receipt(thread_id, 'task-input:' + row['input_id'])
        if receipt == 'pending':
            return _refresh_input_reply_phase(phase, frozen, items, 'input_resume_pending'), response
        status, reason = _consumed_input_reply_status(agent, params, row, receipt)
    discard_pending_natural_user_reply(params)
    return 'finish', replace(response, text='', tool_use_blocks=[], runtime_status=status,
        runtime_reason=reason, runtime_source='input_dependency',
        turn_end_reason='aborted' if status == 'cancelled' else 'error')


# LLM: 输入ID只能定位原owner的canonical行；缺失、损坏、错误绑定必须显式失败。
# 函数用途: 为有界表达复核读取一条准确输入记录，不投影任意metadata。
def _input_reply_row(agent, input_id):
    report = read_json_object_report(input_dependency_path(agent, input_id), context='task_input.reply_finish')
    if report.load_error or not report.payload or report.payload.get('input_id') != input_id:
        raise ValueError('原输入等待记录不可读')
    return report.payload


# LLM: 任务refs是有界查找索引，是否pending仍读每条原行；坏refs不能误当全部输入已结束。
# 函数用途: 找到同规范任务仍待填写的输入，单卡取消不得结束其它输入或任务。
def _remaining_input_reply_row(agent, row):
    task_id = row['scope']['root_task_id']
    link, error = agent.conversation_store.tasks.load_report(task_id)
    if error or link is None:
        raise ValueError('原输入任务不可读')
    for input_id in link.input_dependency_refs:
        candidate = _input_reply_row(agent, input_id)
        if candidate['scope']['root_task_id'] != task_id or candidate['owner'] != row['owner']:
            raise ValueError('原输入任务绑定冲突')
        if row['scope']['agent_kind'] == 'subagent' and candidate['scope']['run_id'] != row['scope']['run_id']:
            continue
        if candidate['status'] == 'pending' and candidate.get('armed') and input_dependency_current(agent, candidate):
            return candidate, link.thread_id
    return None, link.thread_id


def _refresh_input_reply_phase(phase, frozen, items, kind, *, remaining=None):
    if remaining is None and phase['kind'] == kind and items == frozen:
        return 'normal'

    # 只从首版待填项扣减。同批终态合并刷新，任务中另找到的待填项不能续增次数。
    eligible = phase.get('input_refresh_ids')
    if eligible is None:
        eligible = {item['input_id'] for item in frozen if item['status'] == 'pending'}
    resolved = eligible.intersection(item['input_id'] for item in items if item['status'] in _TERMINAL_INPUT_STATUSES)
    if not resolved:
        return 'stale'
    phase['input_refresh_ids'] = eligible - resolved
    # 原生工具拒绝反馈携带旧版事实。仅丢弃过期历史，不重置无效输出计数。
    phase.pop('rejected_tool_feedback', None)
    facts = phase['facts']
    projected = _input_facts(items if remaining is None else [_reply_dependency(remaining, {})])
    phase['kind'] = kind
    facts.pop('input_dependency', None)
    facts.pop('input_dependencies', None)
    facts.update(projected, user_input_required=kind == 'input_wait',
        task_continues_without_more_user_input=kind == 'input_resume_pending',
        resume_wake_registered=kind == 'input_resume_pending')
    return 'changed'


# LLM: handled仅证明信号已消费，不等于业务成功；必须由同owner RuntimeDB证明后继attempt，旧片沿CAS失效不覆盖新片。
# 函数用途: 已消费且有后继时退休过期表达，缺失/坏回执或无后继证据则明确报原Wake不可用。
def _consumed_input_reply_status(agent, params, row, receipt):
    if receipt == 'handled':
        db = agent.subagents.runtime_db
        scope = row['scope']
        caller = db.get_attempt(params.attempt_id)
        current = db.get_agent_run(caller['agent_run_id']) if caller else None
        frozen = db.get_attempt(scope.get('execution_attempt_id', '')) if scope['agent_kind'] == 'subagent' else None
        run = (db.main_agent_run_for_task(scope['root_task_id']) if scope['agent_kind'] == 'main'
               else db.get_agent_run(frozen['agent_run_id']) if frozen else None)
        attempt = db.current_attempt(run['agent_run_id']) if run else None
        if (run and current and run['agent_run_id'] == current['agent_run_id']
                and current['run_id'] == params.run_id
                and attempt and attempt['attempt_id'] != params.attempt_id):
            return 'cancelled', 'TASK_INPUT_SUPERSEDED'
    return 'failed', 'TASK_INPUT_WAKE_UNAVAILABLE'


# LLM: 只处理原provider typed失败，不能吞预算拒绝、中断或编程异常；没有正文时仍让Gateway明确报回复失败。
# 函数用途: 表达请求失败不销毁已登记输入；复核回调竞争后仅结束本次表达，不重发卡或绕过调用预算。
def input_wait_expression_failure(agent, params, exc):
    from ..agent_core.tool_loop.natural_user_reply import (
        finish_natural_user_reply,
        pending_natural_user_reply,
    )
    from ..backends import ModelResponse
    from ..backends.errors import ProviderConfigurationError, ProviderRecoverableError

    phase = pending_natural_user_reply(params)
    if (not phase or phase.get('kind') not in {'input_wait', 'input_resume_pending'}
            or not isinstance(exc, (ProviderConfigurationError, ProviderRecoverableError))):
        return None
    response = ModelResponse(text='', backend=str(getattr(agent.backend, 'name', '')))
    verdict, response = reconcile_input_wait_reply(agent, params, response)
    if verdict == 'finish':
        return response
    return finish_natural_user_reply(params, response, accepted=False, rejection_reason='provider_expression_failure')


# LLM: 归档仅携带准确引用和类型字段；私人表单、方案、密文、令牌及任意handler扩展不能越过此投影。
# 函数用途: 给原工具归档保留等待和凭据生命周期的最小安全事实。
def input_archive_facts(envelope):
    facts = {}
    for key, fields in (('input_dependency', ('input_id', 'status', 'expires_at')),
                        ('credential', ('credential_ref', 'status', 'origin', 'expires_at'))):
        value = envelope.get(key)
        if not isinstance(value, dict):
            continue
        projected = {field: value[field] for field in fields if field in value and isinstance(value[field], (str, int, float))}
        if projected:
            facts[key] = projected
    return facts
