# LLM: 复合监控仍保存于原 scheduler job/runs；本模块只处理纯状态，车道、配额、领取、恢复和历史由原仓库负责。
# 模块用途: 将同一监控的独立规则展开为原运行快照并合回唯一账本，避免长规则阻塞其它规则。
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace

from .rules import normalize_rules
from .schedule import ScheduleValidationError

_RUNTIME_FIELDS = frozenset({'next_run_at', 'last_run_at', 'last_run_status', 'last_error_code',
    'run_count', 'consecutive_failures', 'backoff_until', 'precheck_checkpoint', 'result',
    'definition_generation', 'failure_streak'})
_ACTION_FIELDS = frozenset({'prompt', 'schedule', 'execution', 'execution_target', 'precheck', 'postcheck', 'policy'})
# 规则级失败串是运行计数而非规则定义；落盘收在监控顶层此键下，旧版本规则字段白名单不认识规则内的该字段。
_RULE_FAILURE_STREAKS_KEY = 'rule_failure_streaks'
_DEFINITION_FIELDS = ('schedule', 'prompt', 'use_llm', 'tool', 'execution', 'execution_target',
    'precheck', 'postcheck', 'policy', 'delivery', 'enabled', 'depends_on', 'condition', 'skill_refs',
    'misfire_grace_seconds', 'notification_binding')


# LLM: JSON 布尔与数字是不同类型，Python 却有 True == 1；用户把规则输入 1 改成 true 必须算改定义。JSON 只有一种数字，
#   1 与 1.0 仍相等（schedule.anchor_at 读回为 float，按文本比会把整数旧值误判为修改）；对象键序无关，其余沿原相等语义
#   （含容器比较的同一对象短路）。
# 函数用途: 按 JSON 类型递归比较定义值，供定义代次判定与安装回执辨认共用一个口径。
def same_definition_value(left, right):
    if left is right:
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(same_definition_value(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and type(left) is type(right):
        return len(left) == len(right) and all(map(same_definition_value, left, right))
    return left == right


# LLM: 事件规则唯一权威仍是原 event_source_state.generation；普通旧记录缺字段显式适配为初始代。
# 函数用途: 统一读取 job/rule 定义身份，拒绝损坏计数，不使用 version 或 claim_epoch。
def definition_generation(view):
    if (view.get('schedule') or {}).get('kind') == 'event_source':
        state = (view.get('event_source_state') or {}).get(str(view.get('rule_id') or view.get('id') or '')) or {}
        value = state.get('generation', 1)
    else:
        value = view.get('definition_generation', 1)
    if type(value) is not int or value < 1:
        raise ScheduleValidationError('规则定义代次无效')
    return value


# LLM: 只生成读取适配，不写磁盘；保留原事件 state 的事务内引用，副作用 lease 必须仍写原 store，不能复制脱账。
# 函数用途: 让旧时间/监控记录明确拥有初始定义身份。
def adapt_definition_generations(job):
    result = dict(job)
    if result.get('rules'):
        result['rules'] = [dict(rule) for rule in result['rules']]
    for view in result.get('rules') or [result]:
        if (view.get('schedule') or {}).get('kind') != 'event_source':
            view['definition_generation'] = definition_generation(view)
    return result


# LLM: 只读投影不写盘；规则内运行字段与 update_monitor 运行回退同用 _RUNTIME_FIELDS 一张表剔除，定义代次只经
#   definition_generation 读取（旧记录缺字段适配为初始代，事件规则取原 event_source_state），身份、版本与统计不进入投影。
# 函数用途: 给出单任务或复合监控的用户可改定义及定义代次；自然 tick 只推进运行字段不改投影，用户改定义必改投影。
def monitor_definition_projection(definition: Mapping[str, object]) -> dict:
    projection = {key: deepcopy(definition[key]) for key in ('name', *_DEFINITION_FIELDS) if key in definition}
    if definition.get('rules') is None:
        projection['definition_generation'] = definition_generation(definition)
        return projection
    states = definition.get('event_source_state')
    projection['rules'] = [{**{key: deepcopy(value) for key, value in rule.items() if key not in _RUNTIME_FIELDS},
        'definition_generation': definition_generation({**rule, 'event_source_state': states})}
        for rule in definition['rules']]
    return projection


# LLM: 原事件同步负责退休/取消语义，本函数仅为未覆盖的定义字段推进同一个事件代次；普通规则各自维护唯一代次。
#   installation=True 表示调用方已提交一次新的安装替换（如资产覆盖投递）：存活身份即使定义字段与状态都相同也恰好前进一代，
#   因为脚本等被引用资产的已安装内容可能已变而引用编号不变；回执重放、自然 tick 与无变化编辑不传此标志，代次保持。
# 函数用途: 在原仓库写事务内同步新旧定义身份，名称和运行统计不影响定义。
def sync_definition_generations(job, previous=None, *, retire=False, installation=False):
    from .event_sources import sync_event_sources

    result = sync_event_sources(job, previous, retire=retire)
    old_views = ({r['id']: _view(previous, r) for r in previous['rules']} if previous and previous.get('rules')
                 else {'': previous} if previous else {})
    definitions = result.get('rules') or [result]
    retired = deepcopy((previous or {}).get('definition_generation_tombstones') or {})
    # 单任务身份是空键：单任务与复合规则互转时它与规则一样退出并留 tombstone，转回单任务不能从 1 复用旧代次。
    active_keys = {str(rule.get('id') or '') for rule in definitions} if result.get('rules') else {''}
    for key, old_view in old_views.items():
        if key not in active_keys and (old_view.get('schedule') or {}).get('kind') != 'event_source':
            retired[key] = definition_generation(old_view) + 1
    for rule in definitions:
        key = str(rule.get('id') or '') if result.get('rules') else ''
        view = _view(result, rule) if result.get('rules') else result
        old = old_views.get(key)
        # 单规则迁入 rule1 时沿用原定义身份，不重置为 1。
        if old is None and key == 'rule1' and previous and not previous.get('rules'):
            old = previous
        changed = bool(old and (installation
                                or any(not same_definition_value(view.get(k), old.get(k)) for k in _DEFINITION_FIELDS)
                                or result['status'] != previous['status']))
        seed = max(retired.pop(key, 1), int((result.get('event_source_state', {}).get(key) or {}).get('generation', 1)))
        generation = max(seed, definition_generation(old) + int(changed)) if old else seed
        if (view.get('schedule') or {}).get('kind') == 'event_source':
            state = result['event_source_state'][key]
            # 跨类型与删除重建也必须承接旧代下界；最终只写原事件权威计数。
            if state['generation'] < generation:
                state.update(generation=generation, pending=[])
            rule.pop('definition_generation', None)
        else:
            rule['definition_generation'] = generation
    coalesced = result.get('coalesced_occurrences')
    if isinstance(coalesced, dict):
        retained = {key: receipt for key, receipt in coalesced.items() if key in active_keys}
        if retained:
            result['coalesced_occurrences'] = retained
        else:
            result.pop('coalesced_occurrences', None)
    if retired:
        result['definition_generation_tombstones'] = retired
    else:
        result.pop('definition_generation_tombstones', None)
    return result


# LLM: 取消、旧代及暂停前预留只能收历史；暂停后显式手动试跑仍可结算同代策略，但不能恢复计划。
#   代次只在同一身份内可比：冻结的规则身份（单任务为空）须与当前单元一致，跨形态覆盖后旧规则运行不能按单任务收口。
# 函数用途: 比较冻结 run 的定义来源与当前 job/rule。
def run_matches_definition(job, run):
    manual_paused = (job.get('status') == 'paused' and run.get('trigger') == 'manual'
                     and run.get('definition_status') == 'paused')
    if (job.get('status') != 'active' and not manual_paused) or not job.get('enabled', True) or run.get('cancel_requested_at'):
        return False
    if str(run.get('rule_id') or '') != str(job.get('rule_id') or ''):
        return False
    frozen = run.get('definition_generation', (run.get('event_source') or {}).get('generation', 1))
    return type(frozen) is int and frozen == definition_generation(job)


# LLM: 创建仍由原 owner 锁分配 job/alias；旧单规则字段只用于创建基座，复合对象删去重复权威字段。
# 函数用途: 校验多规则定义，生成原 job 的规则数组及最早到期投影，不执行任务。
def new_monitor(owner, request, now):
    from .repository import _new_job_payload

    definitions = normalize_rules(request.rules)
    first = definitions[0]
    base = _new_job_payload(owner=owner, request=replace(request, rules=None,
        prompt=first['prompt'] or request.name, schedule=first['schedule']), now=now)
    for key in _ACTION_FIELDS:
        base.pop(key, None)
    base.pop('definition_generation', None)
    base['rules'] = [_initialize_rule(rule, now) for rule in definitions]
    base['monitor_schema'] = 'scheduler_monitor.v1'
    return _project(base)


# LLM: 查询校验定义和运行数值，不用展示别名或模型文字推导真实状态；未知字段不能偷偷变成权限。
# 函数用途: 检查账本中的复合监控，防止损坏规则进入执行队列。
def validate_monitor(job):
    if job.get('monitor_schema') != 'scheduler_monitor.v1' or not str(job.get('name') or '').strip():
        raise ScheduleValidationError('监控定义无效')
    normalize_rules([{key: value for key, value in rule.items() if key not in _RUNTIME_FIELDS} for rule in job['rules']])
    for rule in job['rules']:
        if float(rule.get('next_run_at') or 0) < 0 or int(rule.get('run_count') or 0) < 0:
            raise ScheduleValidationError('监控运行字段无效')


# LLM: 只在写 store.json 时调用，不改内存账本。规则内 failure_streak 是运行计数，移到监控顶层映射；本版本新增且
#   取缺省值 None 的定义字段(规则 postcheck、job/规则 policy.on_failure)不落盘，读回时由下方还原为同一缺省值。旧版本的
#   严格白名单(3db9d1300 拒绝未知规则/策略字段→SCHEDULER_JOB_INVALID，日志 actual_type=mappingproxy 只是冻结快照的
#   类型)因此能接受本版本写出的账本；非缺省的新字段原样保留，旧版本对其失败关闭。
# 函数用途: 生成回滚安全的落盘账本浅拷贝，无需改写的 job 原样复用。
def persisted_store(store):
    jobs = store.get('jobs')
    if not isinstance(jobs, dict):
        return store
    return {**store, 'jobs': {identifier: _persisted_job(job) for identifier, job in jobs.items()}}


def _persisted_definition(entry, *, rule):
    policy = entry.get('policy')
    drop_policy_default = isinstance(policy, dict) and 'on_failure' in policy and policy['on_failure'] is None
    if not (drop_policy_default or rule and ('failure_streak' in entry
                                             or 'postcheck' in entry and entry['postcheck'] is None)):
        return entry
    result = {k: v for k, v in entry.items()
              if not rule or k != 'failure_streak' and not (k == 'postcheck' and v is None)}
    if drop_policy_default:
        result['policy'] = {k: v for k, v in policy.items() if k != 'on_failure'}
    return result


def _persisted_job(job):
    if not isinstance(job, dict):
        return job
    result = _persisted_definition(job, rule=False)
    rules = job.get('rules')
    if isinstance(rules, list):
        # None 也记录：读回时逐键还原(已清零的规则仍是 failure_streak=None，而不是缺键)。
        streaks = {str(item['id']): item['failure_streak'] for item in rules if isinstance(item, dict)
                   and 'id' in item and 'failure_streak' in item}
        encoded = [_persisted_definition(item, rule=True) if isinstance(item, dict) else item for item in rules]
        if streaks or any(new is not old for new, old in zip(encoded, rules, strict=True)):
            result = {**{k: v for k, v in result.items() if k != _RULE_FAILURE_STREAKS_KEY}, 'rules': encoded}
            if streaks:
                result[_RULE_FAILURE_STREAKS_KEY] = streaks
    return result


# LLM: 读 store.json 后、校验前调用；顶层映射折回各规则(规则自身已有的值即回滚后旧版写入的优先)，缺省定义字段补回
#   None，使内存形态与改动前逐键一致(定义代次按字典相等比较 policy)。未知形状原样留给原校验报告。
# 函数用途: 把落盘形态原地还原成本版本内存中的 job/规则视图。
def restore_persisted_store(store):
    jobs = store.get('jobs')
    for job in jobs.values() if isinstance(jobs, dict) else ():
        if not isinstance(job, dict):
            continue
        rules = job.get('rules')
        for entry in (job, *(rules if isinstance(rules, list) else ())):
            if isinstance(entry, dict) and isinstance(entry.get('policy'), dict):
                entry['policy'].setdefault('on_failure', None)
        if not isinstance(rules, list):
            continue
        streaks = job.pop(_RULE_FAILURE_STREAKS_KEY, None)
        for rule in rules:
            if isinstance(rule, dict):
                rule.setdefault('postcheck', None)
                if isinstance(streaks, dict) and 'failure_streak' not in rule and str(rule.get('id')) in streaks:
                    rule['failure_streak'] = streaks[str(rule.get('id'))]
    return store


# LLM: 对规则的修改仅影响未来预留；旧单任务显式迁移为 rule1 并保留时间、统计和 checkpoint，来源不可改绑。
# 函数用途: 更新完整规则定义或监控公共字段，保持未改规则的周期及历史身份。
def update_monitor(job, patch, now):
    from .repository import _updated_job

    allowed = {'rules', 'name', 'delivery', 'skill_refs', 'misfire_grace_seconds'}
    if set(patch) - allowed:
        raise ScheduleValidationError('复合监控请在 rules 内修改规则计划、动作或策略')
    if job.get('rules') is None:
        migrated = dict(job)
        migrated['rules'] = [dict(id='rule1', name=str(job['name']), enabled=True, use_llm=True,
            tool=None, depends_on=[], condition=None, delivery=None,
            **{key: deepcopy(job[key]) for key in _ACTION_FIELDS if key in job},
            **{key: deepcopy(job[key]) for key in _RUNTIME_FIELDS if key in job})]
        for key in _ACTION_FIELDS:
            migrated.pop(key, None)
        migrated.pop('failure_streak', None)
        migrated.update(monitor_schema='scheduler_monitor.v1', migration={'from': 'scheduler_job.v1', 'at': now})
        job = migrated
    old = {rule['id']: rule for rule in job['rules']}
    definitions = normalize_rules(patch.get('rules', [{k: v for k, v in r.items() if k not in _RUNTIME_FIELDS} for r in job['rules']]))
    rules = []
    for rule in definitions:
        previous = old.get(rule['id'])
        state = {k: deepcopy(v) for k, v in (previous or {}).items() if k in _RUNTIME_FIELDS}
        if previous is None or previous['schedule'] != rule['schedule'] or previous['enabled'] != rule['enabled']:
            state['next_run_at'] = _initialize_rule(rule, now)['next_run_at']
        rules.append({**rule, **state})
    # 公共字段复用原校验入口，以一条规则的临时视图校验；这个视图不落盘。
    view = _view(job, definitions[0])
    view.pop('rules', None)
    view['prompt'] = view['prompt'] or view['name']
    validated = _updated_job(view, {k: v for k, v in patch.items() if k != 'rules'}, now=now)
    result = {**job, **{k: validated[k] for k in ('name', 'delivery', 'skill_refs', 'misfire_grace_seconds')},
              'rules': rules, 'version': int(job['version']) + 1, 'updated_at': now}
    return _project(sync_definition_generations(result, job))


# LLM: 到期只取本监控启用且已到时的规则；每条规则仍走原 claim/失败退避，状态视图不会保存为第二个 job。
# 函数用途: 为原仓库生成各条规则的独立候选，单规则记录保持原行为。
def due_rule_views(job, now):
    if job.get('rules') is None:
        return [job]
    return [_view(job, rule) for rule in job['rules'] if rule['enabled']
            and 0 < float(rule.get('next_run_at') or 0) <= now and float(rule.get('backoff_until') or 0) <= now]


# LLM: 手动运行必须明确规则；不把多条规则静默缩成第一条，不绕过本规则依赖条件。
# 函数用途: 选择要试跑的准确规则，多个候选时要求调用方说明。
def manual_rule(job, identifier, now):
    candidates = [rule for rule in job['rules'] if rule['id'] == identifier or not identifier]
    if len(candidates) != 1:
        raise ScheduleValidationError('多规则监控 run_now 需要准确 rule_id')
    view=_view(job,candidates[0])
    if not condition_matches(job,view,now):
        raise ScheduleValidationError('规则依赖结果尚未满足')
    return view


# LLM: 规则停用只取消原 queued/claimed 预留，已经 running/waiting 的动作和通知保持冻结版本。
# 函数用途: 找出被停用或移除的准确规则编号，交给原仓库取消入口。
def disabled_rule_ids(previous,current):
    enabled={rule['id'] for rule in current.get('rules') or [] if rule['enabled']}
    return frozenset(rule['id'] for rule in previous.get('rules') or [] if rule['enabled'] and rule['id'] not in enabled)


# LLM: 规则定义与运行字段分开，启停不把 runtime 投影传回定义校验；旧单规则沿原显式迁移。
# 函数用途: 为准确一条规则生成新 enabled 定义，保留其他规则和全部运行统计。
def rule_enable_patch(job,identifier,enabled):
    if not job.get('rules'):
        if identifier!='rule1':
            raise ScheduleValidationError('规则编号不存在')
        job=update_monitor(job,{},0)
    if not any(rule['id']==identifier for rule in job['rules']):
        raise ScheduleValidationError('规则编号不存在')
    return {'rules':[{**{key:value for key,value in rule.items() if key not in _RUNTIME_FIELDS},
        'enabled':enabled if rule['id']==identifier else rule['enabled']} for rule in job['rules']]}


# LLM: 运行快照冻结动作与通知，线程必须隔离以免不同周期共享车道；来源与 owner 不变。
# 函数用途: 把规则转换为原 scheduler run 接受的临时形态。
def _view(job, rule):
    return {**job, **rule, 'name': job['name'], 'rule_id': rule['id'],
        'failure_streak': deepcopy(rule.get('failure_streak')),
        'delivery': job['delivery'] if job['delivery']['mode']=='none' else (rule.get('delivery') or job['delivery']),
        'execution': {**rule['execution'], 'mode': 'isolated'}}


# LLM: 推进周期只合回准确规则运行字段，不覆盖同时被更新的其它规则或监控定义。
# 函数用途: 在原锁事务中更新某条规则的下一次时间与状态投影。
def merge_rule_view(job, view):
    if job.get('rules') is None:
        return view
    result = deepcopy(job)
    for rule in result['rules']:
        if rule['id'] == view['rule_id']:
            rule.update({k: deepcopy(v) for k, v in view.items() if k in _RUNTIME_FIELDS})
            if view['status'] == 'paused' and job['status'] == 'active':
                rule['enabled'] = False
    # 回写当前规则的补跑责任，保留同批其他规则已提交的状态。
    if 'coalesced_occurrences' in result or 'coalesced_occurrences' in view:
        coalesced = result.pop('coalesced_occurrences', {})
        key = view['rule_id']
        receipt = view.get('coalesced_occurrences', {}).get(key)
        if receipt is None:
            coalesced.pop(key, None)
        else:
            coalesced[key] = deepcopy(receipt)
        if coalesced:
            result['coalesced_occurrences'] = coalesced
    result.update(version=int(job['version']) + 1, updated_at=view['updated_at'])
    return _project(result)


# LLM: 次数只在原 mark_run_running 第一次真实开工增加，预留/错过/条件跳过不算执行。
# 函数用途: 保存监控和规则实际开工计数及最后开工时间。
def record_start(job, run, now):
    result = deepcopy(job)
    result.update(run_count=int(job.get('run_count') or 0) + 1, last_run_at=now)
    for rule in result.get('rules', []):
        if rule['id'] == run.get('rule_id'):
            rule.update(run_count=int(rule.get('run_count') or 0) + 1, last_run_at=now)
    return result


# LLM: 旧版本运行不能改新规则定义；结果只来自已成功的工具 JSON，不从 LLM 文案猜条件。
# 函数用途: 将真实终态和确认结果合回规则，原 history 仍保存每次完整运行。
def finish_rule(job, run, now, *, store=None, overlap_policy="backlog"):
    from .repository import _apply_failure_streak_and_followups, _job_after_run

    candidates = [rule for rule in job['rules'] if rule['id'] == run.get('rule_id')]
    if not candidates:
        return {**job, 'last_run_status': run['status'], 'last_error_code': run.get('error_code', '')}
    view = _view(job, candidates[0])
    view.pop('rules', None)
    matched = run_matches_definition(view, run)
    if not matched:
        if store is not None and run.get('trigger') == 'failure_investigation':
            investigated = _apply_failure_streak_and_followups(
                store, view, run, now=now, matched_definition=False
            )
            if (candidates[0].get('schedule') or {}).get('kind') == 'event_source':
                investigated.pop('definition_generation', None)
            if investigated.get('failure_streak') != view.get('failure_streak'):
                result = merge_rule_view(job, {**investigated, 'status': job['status'], 'updated_at': now})
                result.update(last_run_status=run['status'], last_error_code=run.get('error_code', ''))
                return result
        return {**job, 'last_run_status': run['status'], 'last_error_code': run.get('error_code', '')}
    updated = _job_after_run(view, run, now=now, overlap_policy=overlap_policy)
    updated['last_run_at'] = candidates[0].get('last_run_at', 0)
    if run.get('structured_result') is not None and run['status'] == 'done':
        updated['result'] = {'value': deepcopy(run['structured_result']), 'confirmed_at': now,
            'run_id': run['run_id'], 'definition_generation': run.get('definition_generation', 1)}
    if store is not None:
        updated = _apply_failure_streak_and_followups(
            store, updated, run, now=now, matched_definition=matched
        )
    if (candidates[0].get('schedule') or {}).get('kind') == 'event_source':
        updated.pop('definition_generation', None)
    result = merge_rule_view(job, updated)
    result.update(last_run_status=run['status'], last_error_code=run.get('error_code', ''))
    return result


# LLM: 恢复只推进原监控未来周期，不自动补所有漏轮，不重新启用被用户关闭的规则。
# 函数用途: 为暂停后恢复的监控重新计算各启用规则的下次运行时间。
def resume_monitor(job, now):
    from .repository import _resume_next_run

    result = deepcopy(job)
    for rule in result['rules']:
        if rule['enabled']:
            rule['next_run_at'] = _resume_next_run(_view(job, rule), now)
    return _project(result)


# LLM: 条件只读本监控确认结果；缺失、过期、不成功均不触发，依赖不借用其它 owner 或自然语言。
# 函数用途: 对结构化依赖和 JSON 指针作确定性判断。
def condition_matches(job, view, now, *, rules_by_id=None):
    if job.get('rules') is None:
        return True
    rules = rules_by_id if rules_by_id is not None else {rule['id']: rule for rule in job['rules']}
    for key in view['depends_on']:
        upstream = rules.get(key)
        result = upstream.get('result') if upstream else None
        if not result or result.get('definition_generation') != definition_generation(_view(job, upstream)):
            return False
    condition = view.get('condition')
    if condition is None:
        return True
    result = rules[condition['rule_id']].get('result')
    age = condition['max_age_seconds']
    if result is None or now < result['confirmed_at'] or (age and now - result['confirmed_at'] > age):
        return False
    from .precheck import _json_pointer
    try:
        value = _json_pointer(result['value'], condition['pointer'])
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    operation = condition['op']
    if operation == 'exists':
        return True
    if operation == 'truthy':
        return bool(value)
    return (value == condition['value']) if operation == 'eq' else (value != condition['value'])


# LLM: 新规则时间使用原 schedule 解析；未启用没有到期时间，统计从实际开工开始。
# 函数用途: 初始化规则运行字段，不产生执行或通知。
def _initialize_rule(rule, now):
    from .repository import _initial_next_run
    return {**rule, 'next_run_at': _initial_next_run(rule['schedule'], now) if rule['enabled'] else 0,
            'run_count': 0, 'last_run_at': 0, 'last_run_status': '', 'consecutive_failures': 0, 'backoff_until': 0}


# LLM: 顶层 next_run_at 只投影启用且仍有周期的规则，必须合并各自退避；唯一规则状态仍在 rules。
# 函数用途: 刷新监控真正最早可运行时间，避免退避期间按旧周期重复唤醒。
def _project(job):
    enabled = [r for r in job['rules'] if r['enabled']]
    due = [max(float(r.get('next_run_at') or 0), float(r.get('backoff_until') or 0))
           for r in enabled if float(r.get('next_run_at') or 0) > 0]
    return {**job, 'next_run_at': min(due, default=0),
            'status': 'paused' if job['status'] == 'active' and not enabled else job['status']}


# LLM: 在原 owner 仓库锁内分配展示别名，已删除的监控也占编号；别名不是授权或跨 owner 身份。
# 函数用途: 为新监控分配稳定递增编号，避免用户指令误操作重用编号。
def next_alias(store):
    # 非对象的坏 job 条目读不出编号，跳过且原样保留，不阻断健康监控的新建与安装。
    numbers = [int(alias[3:]) for row in store['jobs'].values() if isinstance(row, dict)
               and (alias := str(row.get('alias') or '')).startswith('job') and alias[3:].isdigit()]
    return f"job{max(numbers, default=0) + 1:02d}"


# LLM: 由原 claim 事务调用；仅第一次实际开工写统计，重入 mark_running 不重复增加。
# 函数用途: 在已有仓库锁内把实际开工投回原 job。
def record_run_start(repository,store,run,now):
    if not run.get('started_at'):
        identifier=str(run['job_id'])
        store['jobs'][identifier]=record_start(repository._require_job(store,identifier),run,now)
