# LLM: 复合监控仍保存于原 scheduler job/runs；本模块只处理纯状态，车道、配额、领取、恢复和历史由原仓库负责。
# 模块用途: 将同一监控的独立规则展开为原运行快照并合回唯一账本，避免长规则阻塞其它规则。
from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType

from ..assets.asset_description import (
    AssetDescriptionError,
    apply_description,
    description_view,
    mentioned_but_unreferenced,
    public_description_fields,
    require_description_for_logic_change,
)
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    list_names_beneath,
    read_bytes_beneath,
    write_text_atomic_beneath,
)
from . import watchdog
from .rules import normalize_rules
from .schedule import (
    ScheduleValidationError,
    compute_next_run,
    default_misfire_grace_seconds,
    iso_from_timestamp,
    monitor_pickup_at,
)

_RUNTIME_FIELDS = frozenset({'next_run_at', 'last_run_at', 'last_run_status', 'last_error_code',
    'run_count', 'consecutive_failures', 'backoff_until', 'precheck_checkpoint', 'result',
    'definition_generation', 'failure_streak'})
_ACTION_FIELDS = frozenset({'prompt', 'schedule', 'execution', 'execution_target', 'precheck', 'postcheck', 'policy'})
# 规则级失败串是运行计数而非规则定义；落盘收在监控顶层此键下，旧版本规则字段白名单不认识规则内的该字段。
_RULE_FAILURE_STREAKS_KEY = 'rule_failure_streaks'
_DEFINITION_FIELDS = ('schedule', 'prompt', 'use_llm', 'tool', 'execution', 'execution_target',
    'precheck', 'postcheck', 'pre_script', 'pre_script_inputs', 'credential_targets', 'credential_bindings', 'policy', 'delivery', 'delivery_extras', 'enabled',
    'depends_on', 'condition', 'skill_refs', 'misfire_grace_seconds', 'notification_binding')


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
    if result.get('pending_rounds'):
        current = {str(r['id']) if result.get('rules') else '': definition_generation(r) for r in definitions}
        pending = {key: item for key, item in result['pending_rounds'].items()
                   if current.get(key) == item['definition_generation']}
        if pending:
            result['pending_rounds'] = pending
        else:
            result.pop('pending_rounds')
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


def cancellation_pending(job):
    """Only unconfirmed stop work needs a worker. Bounded, manual-review receipts remain durable."""
    if not isinstance(job, Mapping):
        return False
    pending = job.get('cancel_pending_run_ids', ())
    checks = job.get('cancel_cleanup_checks', {})
    if not isinstance(pending, (list, tuple)) or not isinstance(checks, Mapping):
        return True
    for key in pending:
        check = checks.get(key) if isinstance(key, str) else None
        if not isinstance(check, Mapping) or check.get('outcome') != 'unknown':
            return True
    return False


def _prune_deleted_health(store):
    # health_due is a projection, not notice history. Do not edit the original transaction's mapping.
    due = store.get('health_due')
    jobs = store.get('jobs')
    if isinstance(due, dict) and due and isinstance(jobs, dict) and isinstance(store.get('owner'), Mapping):
        def obsolete(key):
            job = jobs.get(key)
            return (isinstance(job, Mapping) and job.get('status') == 'deleted'
                    and job.get('job_id') == key and job.get('owner') == store.get('owner'))

        store['health_due'] = {key: at for key, at in due.items() if not obsolete(key)}
    return store


# LLM: 只在写 store.json 时调用，不改内存账本。规则内 failure_streak 是运行计数，移到监控顶层映射；本版本新增且
#   取缺省值 None 的定义字段(规则 postcheck、job/规则 policy.on_failure)不落盘，读回时由下方还原为同一缺省值。旧版本的
#   严格白名单(3db9d1300 拒绝未知规则/策略字段→SCHEDULER_JOB_INVALID，日志 actual_type=mappingproxy 只是冻结快照的
#   类型)因此能接受本版本写出的账本；非缺省的新字段原样保留，旧版本对其失败关闭。
# 函数用途: 生成回滚安全的落盘账本浅拷贝，无需改写的 job 原样复用。
def persisted_store(store):
    jobs = store.get('jobs')
    if not isinstance(jobs, dict):
        return store
    return _prune_deleted_health({**store, 'jobs': {key: _persisted_job(job) for key, job in jobs.items()}})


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
    return _prune_deleted_health(store)


def with_delivery_extras(job, patch):
    """按补丁换掉监控的加急和通知名单；补丁没提到时不变，取消后不留空键，从没设置过的记录与原来逐字节相同。"""
    if 'delivery_extras' not in patch:
        return job
    rest = {key: value for key, value in job.items() if key != 'delivery_extras'}
    return {**rest, 'delivery_extras': deepcopy(patch['delivery_extras'])} if patch['delivery_extras'] else rest


# LLM: 对规则的修改仅影响未来预留；旧单任务显式迁移为 rule1 并保留时间、统计和 checkpoint，来源不可改绑。
# 函数用途: 更新完整规则定义或监控公共字段，保持未改规则的周期及历史身份。
def update_monitor(job, patch, now):
    from .repository import _updated_job

    allowed = {'rules', 'name', 'delivery', 'delivery_extras', 'skill_refs', 'misfire_grace_seconds'}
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
    result = {**with_delivery_extras(job, patch), **{k: validated[k] for k in ('name', 'delivery', 'skill_refs', 'misfire_grace_seconds')},
              'rules': rules, 'version': int(job['version']) + 1, 'updated_at': now}
    return _project(sync_definition_generations(result, job))


def single_job_before_restore(job):
    # 单任务迁入复合监控时原身份由 rule1 承接。只沿用它的周期和检查点。
    first = next((rule for rule in job['rules'] if rule['id'] == 'rule1'), {})
    base = {key: value for key, value in job.items() if key not in ('rules', 'rule_uses', 'monitor_schema', 'migration')}
    # 停用的 rule1 没有有效排期（next_run_at=0）：不沿用，留空周期让更新按恢复的周期重新算下次运行。
    scheduled = first.get('enabled', True) is not False and float(first.get('next_run_at') or 0) > 0
    for key in ('next_run_at', 'backoff_until', 'precheck_checkpoint', 'failure_streak', 'consecutive_failures'):
        base.pop(key, None)
        if key in first and (scheduled or key != 'next_run_at'):
            base[key] = first[key]
    base['schedule'] = first.get('schedule') if scheduled else None
    return base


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
    observation = run.get('structured_result')
    # 工具虽失败，已由原 claim 确认的修复事实仍供显式依赖它的规则读取。
    repair_observed = (run['status'] == 'failed' and run.get('delivery_reason') == 'tool_only_internal_result'
                       and isinstance(observation, dict) and observation.get('needs_repair') is True)
    if observation is not None and (run['status'] == 'done' or repair_observed):
        updated['result'] = {'value': deepcopy(observation), 'confirmed_at': now,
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


def has_own_grace(job):
    """用户自己定过宽限。没定过的是按时间表算出来的，有几条规则的老监控只记了第一条规则的。"""
    schedules = [rule['schedule'] for rule in job.get('rules') or ()] or [job['schedule']]
    return job['misfire_grace_seconds'] not in {
        default_misfire_grace_seconds(row) for row in schedules if row['kind'] != 'event_source'}


def uses_interval_window(job):
    schedule = job.get('schedule') or {}
    return (not job.get('rule_id') and not job.get('rules') and schedule.get('kind') == 'every'
            and job.get('misfire_grace_seconds') == default_misfire_grace_seconds(schedule))


def covers_queued_intervals(job, run, started):
    """只合并跨过自然时点才开工的普通 skip 轮。首次开工时间重启后仍可核对。"""
    return (run.get('trigger') == 'due' and run.get('misfire_policy') == 'skip'
            and uses_interval_window(job)
            and started >= run['scheduled_for'] + job['schedule']['every_seconds'])


def _made_up_by_this_round(job, run, back_at, now):
    """停机前排着、开起来才开工的这一轮，就是停机那段的补跑：错过的几次不再另跑一遍，照样告诉布置的人。"""
    from .monitor_attention import record_missed

    due = run['scheduled_for']
    if not due < back_at <= now or run.get('missed_until'):
        return job
    later = compute_next_run(job['schedule'], after=due)
    if back_at - due > job['misfire_grace_seconds'] or later is not None and later < back_at:
        job = record_missed(job, due, back_at, now, later=later, made_up=True)
    if 0 < (job.get('next_run_at') or 0) < back_at:
        job = {**job, 'next_run_at': compute_next_run(job['schedule'], after=back_at) or 0.0}
    return job


def record_run_start(repository, store, run, now):
    late = False
    if not run.get('started_at'):
        identifier = str(run['job_id'])
        job = record_start(repository._require_job(store, identifier), run, now)
        if run.get('trigger') == 'due' and not run.get('rule_id') and run_matches_definition(job, run):
            from .monitor_attention import record_pickup, update_attention_due

            window = repository.monitor_jitter_window_provider
            eligible = monitor_pickup_at(run, owner_id=repository.owner['id'],
                                         **({'window_seconds': window()} if window else {}))
            prior = job
            job = record_pickup(job, run['scheduled_for'], now, eligible_at=eligible)
            late = job is not prior and 'pickup_delay' in job['attention']
            # 显式合并原本就覆盖宽限外的积压。普通 skip 轮还要覆盖宽限内已到达的时点。
            pending = job.get('next_run_at', 0)
            if 0 < pending <= now and (covers_queued_intervals(job, run, now)
                    or (now - pending > job['misfire_grace_seconds'] and uses_interval_window(job))):
                # 先前排队跨过的在线周期仍有自己的身份。显式合并及停机积压沿原时点合并。
                through = repository._pickup_cutoff(now) if run.get('misfire_policy') == 'skip' else now
                if pending <= through:
                    job['next_run_at'] = compute_next_run(job['schedule'], after=through)
            job = _made_up_by_this_round(job, run, repository.gateway_back_at(), now)
            update_attention_due(store, job, now)
        store['jobs'][identifier] = job
    return late


# ---------------------------------------------------------------------------------------------------------------------
# LLM: 以下为监控资产部分。监控描述块按 W0 格式存在调度根下"每个监控一个"旁路文件里，只在描述变化时写，不进入每轮
#   重写的 store.json；uses/rule_uses/creation_basis 是 job 顶层小字段，旧版本解析 job 时不校验未知顶层字段并原样写回；
#   规则字典里不放新键，因为旧版本按规则字段白名单拒绝整条 job。写入一律在调用方已持有的原调度账本写锁内完成，不新增锁。
#   放在本模块而不是新模块：调度包与 assets 包同在运行期导入环内，新模块会被导入边界检查判为加入既有环。
# 用途: 为调度工具、仓库、/schedule 视图和资产适配器提供监控描述（R2）、逻辑版本、声明引用 uses 与"一次需求一个监控"守卫（R1）。


# LLM: assets 包与调度包同在运行期导入环内，只在调用时延迟导入，monitor_state 模块层不新增对它的依赖。
# 函数用途: 校验并返回安全资产 ID（委托 assets.safe_asset_id）。
def _safe_asset_id(value):
    from ..assets import safe_asset_id

    return safe_asset_id(value)



# 描述旁路文件所在的调度根子目录名。
DESCRIPTION_DIR_NAME = 'descriptions'
_SIDECAR_SCHEMA = 'scheduler_monitor_description.v1'
def retired_workflow(job):
    """同一判断用于可变记录和调度器冻结快照。只识别结构化引用，忽略已删除规则的残留。"""
    def references(items):
        return isinstance(items, (list, tuple)) and any(
            isinstance(item, Mapping) and item.get('kind') == 'workflow' for item in items)

    def targets(row):
        target = row.get('execution_target')
        if row.get('workflow_id') or isinstance(target, Mapping) and target.get('kind') == 'workflow':
            return True
        for key in ('tool', 'precheck', 'postcheck'):
            tool = row.get(key)
            if not isinstance(tool, Mapping):
                continue
            if tool.get('name') == 'workflows' or tool.get('tool_name') == 'workflows':
                return True
            args = tool.get('arguments')
            if isinstance(args, Mapping) and str(args.get('action', '')).startswith(('workflows.', 'workflow_runs.')):
                return True
        return references(row.get('uses'))

    if targets(job):
        return True
    uses = job.get('rule_uses')
    rules = job.get('rules')
    return isinstance(rules, (list, tuple)) and any(
        targets(rule) or (isinstance(uses, Mapping) and references(uses.get(rule.get('id'))))
        for rule in rules if isinstance(rule, Mapping))


USES_KINDS: tuple[str, ...] = ('workflow', 'script', 'skill')
# 一组 uses（顶层或单条规则）最多的条目数。
_USES_MAX_COUNT = 32
# creation_basis（用户要求另建监控的原话）最多的字符数。
_CREATION_BASIS_MAX_SIZE = 500
# list 动作与描述符摘要里描述预览最多的字符数。
_DESCRIPTION_PREVIEW_SIZE = 200
# 单个描述旁路文件的读取上限：4000 字正文加 20 条历史远低于此值，超限按无描述处理。
_DESCRIPTION_SIDECAR_MAX_BYTES = 256 * 1024
# SCHEDULER_RECENT_MONITOR_EXISTS 回执里最多列出的候选监控数。
_RECENT_MONITOR_CANDIDATES_MAX_COUNT = 8
# R2 视为"逻辑"的 job 顶层字段；规则内除名称和通知外的定义字段另按规则比较。
_LOGIC_JOB_KEYS = ('prompt', 'schedule', 'execution_target', 'precheck', 'postcheck', 'pre_script', 'pre_script_inputs',
                   'credential_targets', 'credential_bindings', 'skill_refs')
_FAILURE_POLICY_KEYS = ('on_failure', 'failure_pause_after', 'failure_backoff_seconds')
_RULE_NON_LOGIC_KEYS = frozenset({'name', 'delivery'})


# LLM: 错误码放在消息开头并带冒号，工具按 code 返回结构化失败；只用于写前校验，不代表任何副作用。
# 类用途: 携带 uses / new_monitor_basis 等输入的稳定错误码。
class MonitorAssetInputError(ValueError):
    # LLM: code 只取本模块固定的错误码，消息给模型和人看。
    # 函数用途: 保存错误码并生成"错误码: 说明"格式的消息。
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code = code


# LLM: 守卫只看请求自带的本轮请求号与时间窗，不从名称或正文猜"同一需求"；窗口为 0 时只拦同一轮。
# 类用途: 描述一次 create 的 R1 守卫参数。
@dataclass(frozen=True)
class RecentMonitorGuard:
    window_seconds: int
    turn_id: str = ''


# LLM: None 表示该项本次不改；uses/rule_uses 已经过 normalize_uses 规范化；require_description 只由工具 update 打开（R2）。
# 类用途: 把一次工具调用里的描述、声明引用、新建依据和 R1 守卫作为一个值交给原仓库写事务。
@dataclass(frozen=True)
class MonitorAssetChange:
    description: str | None = None
    by_kind: str = 'agent'
    by_display: str = ''
    change_summary: str = ''
    require_description: bool = False
    uses: list | None = None
    rule_uses: dict | None = None
    creation_basis: str = ''
    recent_guard: RecentMonitorGuard | None = field(default=None)
    # P1-4 监控级"允许自修"：None 表示本次不改；只由工具在核实用户本轮原话后传入，存为 job 顶层小字段（旧版本原样写回）。
    allow_self_repair: bool | None = None
    # 宿主补充本次操作的可核验事实，原描述修订摘要仍保持原样。
    notice_detail: str = ''
    # 只有宿主读出旧单任务的前像时才允许从复合规则还原单任务形态。
    restore_single: bool = False
    reverted_revision: int | None = None
    # 仅宿主选择的卡片引用和代次，模型不能在工具参数里指定。
    credential_bindings: dict | None = None


# LLM: 只做形状校验和去重，不读资产目录；kind 不在三类内报 ASSET_KIND_INVALID，id 必须是安全资产 ID，顺序保持首次出现。
# 函数用途: 规范化工具输入里的一组声明引用 [{kind, id}]。
def normalize_uses(raw, *, field_name: str = 'uses') -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise MonitorAssetInputError('TOOL_INVALID_ARGUMENTS', f'{field_name} 必须是 [{{"kind": ..., "id": ...}}] 数组')
    if len(raw) > _USES_MAX_COUNT:
        raise MonitorAssetInputError('TOOL_INVALID_ARGUMENTS', f'{field_name} 最多 {_USES_MAX_COUNT} 项')
    result, seen = [], set()
    for item in raw:
        if not isinstance(item, dict) or set(item) - {'kind', 'id'}:
            extra = sorted(map(str, set(item) - {'kind', 'id'})) if isinstance(item, dict) else []
            raise MonitorAssetInputError('TOOL_INVALID_ARGUMENTS', (
                f'{field_name} 的每一项只能包含 kind 和 id'
                + (f'，收到多余字段 {"、".join(extra)}（type 改写成 kind，workflow_id/script_id/ref 改写成 id；uses 不带版本）'
                   if extra else f'，收到 {type(item).__name__}')
                + '；例: [{"kind": "workflow", "id": "<工作流ID>"}]'))
        kind = item.get('kind')
        if kind not in USES_KINDS:
            raise MonitorAssetInputError('ASSET_KIND_INVALID', f'{field_name} 的 kind 只能是 workflow、script 或 skill')
        try:
            identifier = _safe_asset_id(item.get('id'))
        except ValueError:
            raise MonitorAssetInputError('TOOL_INVALID_ARGUMENTS',
                                         f'{field_name} 的 id 必须是 1～128 位安全资产 ID（字母数字开头，可含 _ . -）') from None
        if (kind, identifier) not in seen:
            seen.add((kind, identifier))
            result.append({'kind': kind, 'id': identifier})
    return result


# LLM: 读路径不抛错：旧版本或手改账本里的坏条目逐条丢弃，只保留合法 kind/id，最多取上限条。
# 函数用途: 把已落盘的一组 uses 归一成只读列表。
def _stored_uses(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    result, seen = [], set()
    for item in raw[:_USES_MAX_COUNT]:
        if not isinstance(item, dict) or item.get('kind') not in USES_KINDS:
            continue
        try:
            identifier = _safe_asset_id(item.get('id'))
        except ValueError:
            continue
        if (item['kind'], identifier) not in seen:
            seen.add((item['kind'], identifier))
            result.append({'kind': item['kind'], 'id': identifier})
    return result


# LLM: 只读 job 顶层 uses；没有或损坏时返回空列表。
# 函数用途: 读取监控级（单任务即主提示词）声明的 uses。
def declared_uses(job) -> list[dict]:
    return _stored_uses(job.get('uses')) if isinstance(job, dict) else []


# LLM: 按当前规则编号过滤顶层 rule_uses 映射，已删除规则（含回退后旧版本删掉的规则）的残留不返回。
# 函数用途: 读取每条规则声明的 uses。
def declared_rule_uses(job) -> dict[str, list[dict]]:
    if not isinstance(job, dict):
        return {}
    rules, stored = job.get('rules'), job.get('rule_uses')
    if not isinstance(rules, list) or not isinstance(stored, dict):
        return {}
    result = {}
    for rule in rules:
        identifier = str(rule.get('id') or '') if isinstance(rule, dict) else ''
        uses = _stored_uses(stored.get(identifier)) if identifier else []
        if uses:
            result[identifier] = uses
    return result


# LLM: Wave 2 与视图共用的只读入口；规则级 uses 只通过本函数或工具 get 读取，不在规则字典内落盘。
# 函数用途: 返回 {'uses': 监控级声明, 'rules': {rule_id: 规则级声明}}。
def monitor_declared_uses(job) -> dict:
    return {'uses': declared_uses(job), 'rules': declared_rule_uses(job)}


# LLM: 名称、通知和运行字段不算逻辑；规则按原 _RUNTIME_FIELDS 剔除运行投影，uses 读规范化后的值。
# 函数用途: 生成 R2 比较用的监控逻辑投影。
def monitor_logic_projection(job) -> dict:

    job = job if isinstance(job, dict) else {}
    projection = {key: job.get(key) for key in _LOGIC_JOB_KEYS}
    projection['credential_targets'] = job.get('credential_targets', [])
    if not job.get('rules'):
        from .policy import normalize_policy
        policy = normalize_policy(job.get('policy'))
        projection['failure_policy'] = {key: policy[key] for key in _FAILURE_POLICY_KEYS}
    else:
        projection['failure_policy'] = None
    projection['uses'] = declared_uses(job)
    rules = job.get('rules')
    projection['rules'] = ([{key: value for key, value in rule.items()
                             if key not in _RUNTIME_FIELDS and key not in _RULE_NON_LOGIC_KEYS}
                            for rule in rules if isinstance(rule, dict)] if isinstance(rules, list) else None)
    projection['rule_uses'] = declared_rule_uses(job)
    return projection


# LLM: 按 JSON 类型逐键比较（布尔与数字不同、1 与 1.0 相同、对象键序无关），只返回有差异的键名。
# 函数用途: 列出一次修改动到的逻辑字段，供 R2 校验与描述历史摘要使用。
def logic_changed_keys(before, after) -> list[str]:

    old, new = monitor_logic_projection(before), monitor_logic_projection(after)
    return [key for key in old if not same_definition_value(old[key], new[key])]


# LLM: 单任务取原 definition_generation，复合监控取各规则定义代次（事件规则读原 event_source_state）之和，两者都再加
#   已删规则墓碑，删规则、复合转回单任务都只增不减；不计单任务迁入 rule1 时留下的空键墓碑（rule1 已承接同一身份，计入
#   会重复）。新建 n 条规则的复合监控从 vn 起。运行、改名、改描述、改 uses 都不改变它；损坏的代次按 1 读，读路径不抛错。
# 函数用途: 计算对外展示的监控逻辑版本，替代随运行上涨的记录 version。
def monitor_logic_version(job) -> int:

    if not isinstance(job, dict):
        return 1
    rules = job.get('rules')
    try:
        if isinstance(rules, list) and rules:
            states = job.get('event_source_state')
            total = sum(definition_generation({**rule, 'event_source_state': states}) for rule in rules)
        else:
            total = definition_generation(job)
        tombstones = job.get('definition_generation_tombstones')
        if isinstance(tombstones, dict):
            total += sum(value for key, value in tombstones.items() if key and type(value) is int and value > 0)
        return total
    except (ScheduleValidationError, TypeError, ValueError, AttributeError, KeyError):
        return 1


# LLM: job_id 只接受原仓库生成的 job_ 前缀安全 ID，旁路文件名与 job_id 一一对应，不拼接任意路径。
# 函数用途: 返回描述旁路文件相对调度根的路径片段。
def _sidecar_parts(job_id) -> tuple[str, str]:
    identifier = _safe_asset_id(job_id)
    if not identifier.startswith('job_'):
        raise ValueError('监控编号必须以 job_ 开头')
    return DESCRIPTION_DIR_NAME, identifier + '.json'


# LLM: nofollow 有界读（prefix 给出时从 owner 根逐段核验 data/scheduler）；缺失、损坏、超限、job 或 owner 不符都按
#   "无描述"返回 None，读路径不因描述坏掉而失败。
# 函数用途: 读取一个监控的描述块（W0 格式，未归一化）。
def read_description_block(root, job_id, *, owner=None, prefix: tuple[str, ...] = ()) -> dict | None:
    try:
        raw = read_bytes_beneath(Path(root), (*prefix, *_sidecar_parts(job_id)), max_bytes=_DESCRIPTION_SIDECAR_MAX_BYTES)
    except (OSError, ValueError, ManagedFileReadLimitExceeded):
        return None
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if (not isinstance(payload, dict) or payload.get('schema_version') != _SIDECAR_SCHEMA
            or payload.get('job_id') != job_id or (owner is not None and payload.get('owner') != owner)):
        return None
    block = payload.get('description')
    return dict(block) if isinstance(block, dict) else None


# LLM: 先列一次目录，只读确有旁路文件的监控；目录缺失或不可读时整体按无描述处理。
# 函数用途: 批量读取一组监控的描述块，返回 {job_id: block}。
def read_description_blocks(root, job_ids, *, owner=None) -> dict[str, dict]:
    try:
        names = frozenset(list_names_beneath(Path(root), (DESCRIPTION_DIR_NAME,)))
    except (OSError, ValueError):
        return {}
    result = {}
    for job_id in job_ids:
        if isinstance(job_id, str) and job_id + '.json' in names:
            block = read_description_block(root, job_id, owner=owner)
            if block is not None:
                result[job_id] = block
    return result


# LLM: 只在调用方已持原调度账本写锁（_owned_store_write：配额→资产根→store.json）时调用；按原配额准入核算后原子替换，不建锁文件。
# 函数用途: 写入一个监控的描述旁路文件。
def _write_description_block(repository, job_id: str, block: dict, admission) -> None:
    from ..user_space.owner_quota import OwnerQuotaChange

    parts = _sidecar_parts(job_id)
    text = json.dumps({'schema_version': _SIDECAR_SCHEMA, 'job_id': job_id, 'owner': dict(repository.owner),
                       'description': block}, ensure_ascii=False, sort_keys=True) + '\n'
    admission.check([OwnerQuotaChange(repository.root.joinpath(*parts), len(text.encode('utf-8')))])
    write_text_atomic_beneath(repository.root, parts, text)


# LLM: 只拼接改动键名，不复制正文；没有逻辑改动时标明仅改描述，历史由 W0 截断到上限。
# 函数用途: 为描述历史生成改动摘要。
def _change_summary(change: MonitorAssetChange, changed: list[str], *, first: bool) -> str:
    if change.change_summary:
        return change.change_summary
    if first and not changed:
        return '首次写入描述'
    return ('更新描述；逻辑改动：' + '、'.join(changed)) if changed else '仅更新描述'


# 每个监控保留的已提交逻辑变更前像数。
MONITOR_UNDO_HISTORY_COUNT = 3


def _monitor_snapshot_parts(job):
    directory, filename = _sidecar_parts(job['job_id'])
    # cand8 只认 <job_id>.json，且描述文件限 256 KiB。长规则前像单独存放。
    return directory, filename + '.undo'


def _read_monitor_snapshots(repository, job):
    raw = read_bytes_beneath(repository.root, _monitor_snapshot_parts(job))
    if raw is None:
        return []
    try:
        payload = json.loads(raw)
        if (payload['schema'] == 'monitor_logic_undo.v1' and payload['job_id'] == job['job_id']
                and payload['owner'] == repository.owner and isinstance(payload['snapshots'], list)
                and all(isinstance(row['logic'], dict) and type(row['revision']) is int for row in payload['snapshots'])):
            return payload['snapshots']
    except (KeyError, ValueError, TypeError):
        pass
    raise MonitorAssetInputError('SCHEDULER_UNDO_HISTORY_INVALID', '监控的历史快照损坏，请先恢复这份快照再修改监控。')


def _write_monitor_snapshots(repository, job, admission, rows):
    from ..user_space.owner_quota import OwnerQuotaChange

    parts = _monitor_snapshot_parts(job)
    text = json.dumps({'schema': 'monitor_logic_undo.v1', 'job_id': job['job_id'], 'owner': repository.owner,
                       'snapshots': rows}, ensure_ascii=False, separators=(',', ':')) + '\n'
    admission.check([OwnerQuotaChange(repository.root.joinpath(*parts), len(text.encode()))])
    write_text_atomic_beneath(repository.root, parts, text)


def _compact_monitor_snapshots(repository, job, admission, rows):
    import logging

    # 主账已经提交。若收紧磁盘窗口失败，下次写入仍按主账选取最近三次。
    try:
        _write_monitor_snapshots(repository, job, admission, rows[-MONITOR_UNDO_HISTORY_COUNT:])
    except (OSError, RuntimeError, ValueError) as exc:
        logging.getLogger(__name__).warning('MONITOR_UNDO_COMPACTION_DEFERRED error_type=%s', type(exc).__name__)


def prior_monitor_snapshots(repository, job, current):
    rows = _read_monitor_snapshots(repository, job)
    committed = (job.get('attention') or {}).get('change_revision', 0)
    if rows and rows[-1]['revision'] > committed and rows[-1]['revision'] == description_view(current)['revision']:
        # 上次在旁路写完后、主账提交前中断，重试不能把未提交的描述当成旧正文。
        current = rows[-1]['description']
    return [row for row in rows if row['revision'] <= committed][-MONITOR_UNDO_HISTORY_COUNT:], current


def stage_monitor_snapshot(repository, job, admission, rows, current, revision, after_commit):
    from functools import partial

    snapshot = {'revision': revision, 'logic': monitor_logic_projection(job), 'description': current,
                'rule_display': {r['id']: {k: r.get(k) for k in ('name', 'delivery')} for r in job.get('rules') or []},
                'single_execution': job.get('execution'), 'single_policy': job.get('policy')}
    staged = [*rows, snapshot]
    _write_monitor_snapshots(repository, job, admission, staged)
    if len(staged) > MONITOR_UNDO_HISTORY_COUNT:
        # 提交窗口保住上一版的第三个前像，主账和通知落盘后才淘汰。
        after_commit.append(partial(_compact_monitor_snapshots, repository, job, admission, staged))


def monitor_description_from_definition(job):
    from ..assets.asset_graph_reads import monitor_snapshot, monitor_view
    from ..assets.description_generator import deterministic_description

    return deterministic_description('monitor', monitor_snapshot(monitor_view(job['job_id'], job, None), job))


# LLM: 在原仓库写锁内、store 落盘前调用：先合入 uses，再按 R2 比较改前改后的逻辑投影；需要描述却没给时在任何写入前拒绝；
#   描述旁路文件先于 store 写入，后续失败最多出现"描述比逻辑新"，不会出现"逻辑改了描述却没改"。
# 函数用途: 把一次更新里的 uses 与描述合入待写 job，返回新 job。
def apply_monitor_asset_change(repository, before: dict, after: dict, change: MonitorAssetChange, admission, *, now: float,
                               after_commit) -> dict:
    result = dict(after)
    if change.uses is not None:
        if change.uses:
            result['uses'] = [dict(item) for item in change.uses]
        else:
            result.pop('uses', None)
    if change.allow_self_repair is not None:
        if change.allow_self_repair:
            result['allow_self_repair'] = True
        else:
            result.pop('allow_self_repair', None)
    rules = result.get('rules')
    if isinstance(rules, list):
        identifiers = [str(rule.get('id') or '') for rule in rules if isinstance(rule, dict)]
        stored = before.get('rule_uses') if isinstance(before.get('rule_uses'), dict) else {}
        merged = {key: _stored_uses(stored.get(key)) for key in identifiers}
        for key, uses in (change.rule_uses or {}).items():
            if key in merged:
                merged[key] = [dict(item) for item in uses]
        merged = {key: uses for key, uses in merged.items() if uses}
        if merged:
            result['rule_uses'] = merged
        else:
            result.pop('rule_uses', None)
    else:
        result.pop('rule_uses', None)
    changed = logic_changed_keys(before, result)
    reverting = change.reverted_revision is not None
    # 重新解析旧目标后可能正好等于当前目标。撤销仍是一份新的变更，保留它自己的前像与通知。
    record_change = bool(changed) or reverting
    targets_only = bool(changed) and set(changed) <= {'credential_targets', 'credential_bindings'}
    if change.require_description and not targets_only:
        require_description_for_logic_change(record_change, change.description)
    description = change.description
    supplied = isinstance(description, str) and description.strip()
    if not record_change and not supplied:
        return result
    job_id = str(result['job_id'])
    current = read_description_block(repository.root, job_id, owner=repository.owner)
    if record_change:
        snapshots, current = prior_monitor_snapshots(repository, before, current)
    if not supplied:
        # 只改目标也要留前像。沿用已提交的说明，旧监控缺说明时才按定义生成。
        previous = description_view(current)['text'] if targets_only else ''
        description = previous or monitor_description_from_definition(result)
    block = apply_description(current, description, by_kind=change.by_kind, by_display=change.by_display,
                              now=now, change_summary=_change_summary(change, changed,
                                                                      first=description_view(current)['revision'] == 0))
    if record_change:
        from .monitor_attention import queue_monitor_change
        # 旧旁路文件可能被手动删除。已经提交的提醒版本不能复用。
        revision = max(block['revision'], (before.get('attention') or {}).get('change_revision', 0) + 1)
        block['revision'] = block['history'][-1]['revision'] = revision
        stage_monitor_snapshot(repository, before, admission, snapshots, current, revision, after_commit)
        summary = block['history'][-1]['summary']
        if change.notice_detail:
            summary += '。' + change.notice_detail
        result = queue_monitor_change(result, revision, summary, description_first_line(block), now)
    _write_description_block(repository, job_id, block, admission)
    return result


# LLM: 只认请求带来的来源会话、创建者与本轮请求号；已删除监控不算；同一轮按 source_request_id 的请求号前缀判断。
# 函数用途: 找出同一会话、同一创建者在同一轮或时间窗内新建的监控（按创建时间倒序）。
def recent_monitor_candidates(jobs, *, source_thread_id: str, creator, guard: RecentMonitorGuard, now: float) -> list[dict]:
    if not source_thread_id or guard is None:
        return []
    matches = []
    for job in jobs:
        # 写锁内是可变 dict，锁外预检是只读快照的 MappingProxyType；用具体类型判断，不走 ABC isinstance。
        if type(job) not in (dict, MappingProxyType) or job.get('status') == 'deleted':
            continue
        if str(job.get('source_thread_id') or job.get('thread_id') or '') != source_thread_id:
            continue
        if (job.get('creator') or None) != (creator or None):
            continue
        created = job.get('created_at')
        created = float(created) if type(created) in (int, float) else 0.0
        request_id = str(job.get('source_request_id') or '')
        same_turn = bool(guard.turn_id) and ':' in request_id and request_id.rpartition(':')[0] == guard.turn_id
        if same_turn or (guard.window_seconds > 0 and 0 <= now - created <= guard.window_seconds):
            matches.append(job)
    matches.sort(key=lambda row: (-float(row.get('created_at') or 0), str(row.get('job_id'))))
    return matches[:_RECENT_MONITOR_CANDIDATES_MAX_COUNT]


# LLM: create 写锁外只读预检：用按 stat 缓存的只读快照扫一遍原始 job（不逐条校验、不深拷贝，也不走 list_jobs 全量解析）；
#   请求号重放优先返回；守卫命中只用于在建立后台执行线程前提前拒绝，权威判定仍在 create 写锁内由 admit_new_monitor 复核。
# 函数用途: 返回 (是否请求号重放, 近期同会话同创建者的监控候选)。
def monitor_create_precheck(repository, *, source_request_id: str, source_thread_id: str, creator, guard: RecentMonitorGuard,
                            now: float, check_recent: bool = True) -> tuple[bool, list]:
    store = repository._store_snapshot(readonly=True, include_clock=False)
    rows = [row for row in store['jobs'].values() if type(row) in (dict, MappingProxyType)]
    if source_request_id and any(row.get('source_request_id') == source_request_id for row in rows):
        return True, []
    if not check_recent:
        return False, []
    return False, recent_monitor_candidates(rows, source_thread_id=source_thread_id, creator=creator, guard=guard, now=now)


# LLM: 候选描述只取首行预览，读不到描述时明确写"暂无描述"，不回显提示词正文。
# 函数用途: 把守卫命中的监控转成回执行。
def recent_monitor_rows(repository, jobs: list[dict]) -> list[dict]:
    blocks = read_description_blocks(repository.root, [job.get('job_id') for job in jobs], owner=repository.owner)
    return [{'job_id': job.get('job_id'), 'alias': job.get('alias') or job.get('job_id'), 'name': str(job.get('name') or ''),
             'description_first_line': description_first_line(blocks.get(job.get('job_id'))) or '暂无描述',
             'created_at': iso_from_timestamp(job.get('created_at'))} for job in jobs]


# LLM: 在原仓库 create 写锁内、请求号去重之后调用（重放仍返回原 job）；守卫命中且没有 new_monitor_basis 时写入前拒绝；
#   描述旁路文件先于 store 写入，失败时最多留下一个没有 job 的孤立描述文件，不会出现没有描述的新监控。
# 函数用途: 执行 R1 守卫并把描述、uses、creation_basis 合入新 job。
def admit_new_monitor(repository, store: dict, job: dict, change: MonitorAssetChange | None, admission, *, now: float) -> dict:
    if change is None:
        return job
    if change.recent_guard is not None and not change.creation_basis:
        candidates = recent_monitor_candidates(
            [raw for raw in store.get('jobs', {}).values() if isinstance(raw, dict)],
            source_thread_id=str(job.get('source_thread_id') or job.get('thread_id') or ''),
            creator=job.get('creator'), guard=change.recent_guard, now=now)
        if candidates:
            from .repository import SchedulerRecentMonitorExists

            raise SchedulerRecentMonitorExists(recent_monitor_rows(repository, candidates))
    result = dict(job)
    if change.uses:
        result['uses'] = [dict(item) for item in change.uses]
    identifiers = [str(rule.get('id') or '') for rule in result.get('rules') or () if isinstance(rule, dict)]
    rule_uses = {key: [dict(item) for item in uses] for key, uses in (change.rule_uses or {}).items()
                 if key in identifiers and uses}
    if rule_uses:
        result['rule_uses'] = rule_uses
    if change.creation_basis:
        result['creation_basis'] = change.creation_basis
    if change.allow_self_repair:
        result['allow_self_repair'] = True
    if isinstance(change.description, str) and change.description.strip():
        block = apply_description(None, change.description, by_kind=change.by_kind, by_display=change.by_display,
                                  now=now, change_summary=_change_summary(change, [], first=True))
        _write_description_block(repository, str(result['job_id']), block, admission)
    return result


# LLM: 用户原话只去首尾空白，不改写内容；长度 1～500 字，宿主无法证明"原样"，由模型按工具说明负责。
# 函数用途: 校验 new_monitor_basis。
def normalize_creation_basis(raw) -> str:
    if raw is None:
        return ''
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > _CREATION_BASIS_MAX_SIZE:
        raise MonitorAssetInputError('TOOL_INVALID_ARGUMENTS',
                                     f'new_monitor_basis 必须是用户要求另建监控的原话，1～{_CREATION_BASIS_MAX_SIZE} 字')
    return raw.strip()


# LLM: 只取第一条非空行并截断到预览上限；没有描述返回空串。
# 函数用途: 生成描述首行，供候选、列表与描述符摘要使用。
def description_first_line(block) -> str:
    text = description_view(block)['text']
    line = next((row.strip() for row in text.splitlines() if row.strip()), '')
    return line[:_DESCRIPTION_PREVIEW_SIZE]


# LLM: 只读；include_history 只给 get 详情用；没有描述时按 W0 返回空正文、source=none；规则级 uses 由调用方放进各规则。
# 函数用途: 生成工具 get/create/update 回执里的监控描述、逻辑版本、监控级 uses 与新建依据字段。
def monitor_detail_fields(job: dict, block, *, include_history: bool) -> dict:
    fields = public_description_fields(block, include_history=include_history)
    fields.update(logic_version=monitor_logic_version(job), uses=declared_uses(job),
                  creation_basis=str(job.get('creation_basis') or ''),
                  allow_self_repair=job.get('allow_self_repair') is True)
    return fields


# LLM: 每次调用只读一次资产目录：工作流/固定脚本取本 owner 已提交目录，skill 取本轮能力快照；没有 owner 根返回 None
#   （不做存在性和 R4 提示），目录读失败返回 'unavailable'，调用方只提示一次，不阻断写入。
# 函数用途: 列出本 owner 可被监控引用的资产 (kind, id, name)。
def owner_asset_index(agent):
    from ..assets import skill_asset_id
    from ..assets.workspace_assets import WorkspaceAssetOverlay

    home = getattr(getattr(agent, 'home_paths', None), 'owner_home_dir', None)
    if home is None:
        return None
    rows = []
    try:
        overlay = WorkspaceAssetOverlay(owner_home=home)
        for kind in ('workflow', 'script'):
            rows.extend((kind, str(row.get('id') or ''), str(row.get('name') or '')) for row in overlay.list_assets(kind))
    except (OSError, ValueError, LookupError, RuntimeError):
        return 'unavailable'
    try:
        entries = agent.current_skill_snapshot().enabled_entries()
    except (AttributeError, OSError, ValueError, LookupError, RuntimeError, TypeError):
        entries = ()
    for entry in entries:
        stable_id = str(getattr(entry, 'stable_id', '') or '')
        try:
            identifier = skill_asset_id(stable_id.partition(':')[2] if ':' in stable_id else stable_id)
        except ValueError:
            continue
        rows.append(('skill', identifier, str(getattr(entry, 'name', '') or '')))
    return rows


# LLM: 声明的 uses 不存在只提示不报错（资产可能稍后才建）；R4 只做 W0 子串提示，连线仍只认结构化 ID；
#   引用集合 = 声明 uses + 原适配器从执行目标、skill_refs、规则工具/预检推导的引用。
# 函数用途: 生成 create/update 回执里的非阻断 warnings。
def monitor_reference_warnings(agent, job: dict, description_text: str) -> list[dict]:
    from ..assets.monitor_adapter import monitor_asset_refs

    declared = monitor_declared_uses(job)
    uses = [*declared['uses'], *(item for rows in declared['rules'].values() for item in rows)]
    index = owner_asset_index(agent)
    if index is None:
        return []
    if index == 'unavailable':
        return [{'code': 'ASSET_INDEX_UNAVAILABLE', 'detail': '资产目录暂时无法读取，本次未核对 uses 是否存在、也未做描述引用提示。'}]
    known = {(kind, identifier) for kind, identifier, _name in index}
    warnings, seen = [], set()
    for item in uses:
        key = (item['kind'], item['id'])
        if key not in known and key not in seen:
            seen.add(key)
            warnings.append({'code': 'ASSET_REF_NOT_FOUND', 'kind': item['kind'], 'id': item['id'],
                             'detail': f"{item['kind']}:{item['id']} 当前不在本空间资产里；已保存声明，资产建好后连线自动生效。"})
    refs = monitor_asset_refs(job)
    referenced = [(kind[:-1], identifier) for kind in ('workflows', 'scripts', 'skills') for identifier in refs.get(kind, [])]
    for item in mentioned_but_unreferenced(description_text, index, referenced):
        warnings.append({'code': 'DESCRIPTION_REF_MISSING', 'kind': item['kind'], 'id': item['id'],
                         'detail': f"描述提到 {item['kind']}:{item['id']}，但监控没有配置它。"
                                   "只需说明时请修正描述。需要执行时请把步骤写进监控指令，固定的前置脚本用 pre_script。"})
    return warnings


# LLM: list 只带描述前 200 字预览、描述版本与逻辑版本，不带历史。
# 函数用途: 生成工具 list 每一行的描述摘要字段。
def monitor_list_fields(job: dict, block) -> dict:
    view = description_view(block)
    return {'description': view['text'][:_DESCRIPTION_PREVIEW_SIZE], 'description_revision': view['revision'],
            'logic_version': monitor_logic_version(job)}


# LLM: 只接受原仓库、带 scheduler_repository 的 Agent、带 repository 的调度服务，或规范 owner 根路径；路径入口读 store 自带
#   owner 身份构造只读初始化的仓库（不建历史索引、不碰全局到期索引），配额沿 owner 策略。
# 函数用途: 把 Wave 2 合同的 owner_home_or_service 参数解析成原调度仓库。
def _resolve_repository(owner_home_or_service):
    from .repository import SchedulerNotFoundError, SchedulerRepository

    if isinstance(owner_home_or_service, SchedulerRepository):
        return owner_home_or_service
    for name in ('scheduler_repository', 'repository'):
        candidate = getattr(owner_home_or_service, name, None)
        if isinstance(candidate, SchedulerRepository):
            return candidate
    if not isinstance(owner_home_or_service, (str, Path)):
        raise TypeError('owner_home_or_service 必须是 owner 根路径、SchedulerRepository、Agent 或 SchedulerService')
    home = Path(owner_home_or_service).absolute()
    try:
        raw = read_bytes_beneath(home, ('data', 'scheduler', 'store.json'))
    except (OSError, ValueError) as exc:
        raise SchedulerNotFoundError('owner scheduler store is unavailable') from exc
    owner = (json.loads(raw) if raw else {}).get('owner')
    if not isinstance(owner, dict) or not all(isinstance(owner.get(key), str) and owner[key] for key in ('provider', 'kind', 'id')):
        raise SchedulerNotFoundError('owner scheduler store is unavailable')
    from ..user_space.owner_quota import owner_quota_enforcer_from_policy

    return SchedulerRepository(home / 'data' / 'scheduler', owner_provider=owner['provider'], owner_kind=owner['kind'],
                               owner_id=owner['id'], quota_enforcer=owner_quota_enforcer_from_policy(home),
                               initialize_storage=False)


# LLM: 与工具同一存储、同一把原账本写锁；只写描述旁路文件，不改 job 记录、不推进 version 或逻辑版本；
#   expected_version 给出时按原 CAS 核对 job 当前记录版本，已删除或不存在的监控报 SCHEDULER_NOT_FOUND。
#   expected_description_revision 给出时在同一把锁内核对描述版本（没有描述为 0），不一致报 ASSET_REVISION_CONFLICT，
#   供 R3 回填做到"锁内确认没人改过描述才写"，绝不覆盖用户刚写的描述。
# 函数用途: Wave 2 合同：从代码写入或更新一个监控的描述（存量回填、影子切换），返回写入后的对外描述字段。
def set_monitor_description(owner_home_or_service, job_id, text, *, by_kind, by_display='', change_summary='',
                            expected_version=None, expected_description_revision=None) -> dict:
    repository = _resolve_repository(owner_home_or_service)
    with repository._owned_store_write() as admission:
        store = repository._load_store_unlocked(recover=False, include_clock=False)
        repository._require_mutable_job(store, str(job_id), expected_version)
        current = read_description_block(repository.root, str(job_id), owner=repository.owner)
        actual = description_view(current)['revision']
        if expected_description_revision is not None and actual != expected_description_revision:
            raise AssetDescriptionError('ASSET_REVISION_CONFLICT',
                                        f'description expected={expected_description_revision}, actual={actual}')
        block = apply_description(current, text, by_kind=by_kind, by_display=by_display, change_summary=change_summary)
        _write_description_block(repository, str(job_id), block, admission)
    return {'job_id': str(job_id), **public_description_fields(block, include_history=True)}


# LLM: 只读、不取锁；路径入口不核对 owner（旁路文件自带 job_id 校验），仓库入口额外核对 owner。
# 函数用途: Wave 2 合同：读取一个监控的描述块（W0 格式），没有描述返回 None。
def monitor_description_block(owner_home_or_service, job_id) -> dict | None:
    from .repository import SchedulerRepository

    repository = owner_home_or_service if isinstance(owner_home_or_service, SchedulerRepository) else next(
        (candidate for name in ('scheduler_repository', 'repository')
         if isinstance(candidate := getattr(owner_home_or_service, name, None), SchedulerRepository)), None)
    if repository is not None:
        return read_description_block(repository.root, str(job_id), owner=repository.owner)
    if not isinstance(owner_home_or_service, (str, Path)):
        raise TypeError('owner_home_or_service 必须是 owner 根路径、SchedulerRepository、Agent 或 SchedulerService')
    return read_description_block(Path(owner_home_or_service).absolute(), str(job_id), prefix=('data', 'scheduler'))


def register_stall(store, job, terminal, now):

    batch = dict(store.get('stall_batch') or {})
    # 未处理的上一批保持同一截止，避免进程重启或持续涌入推迟结算。
    if not batch.get('until'):
        batch = {'until': now + watchdog.SHARED_WINDOW_SECONDS, 'opened_at': now, 'jobs': {}, 'running': 1 + sum(
            r.get('status') in ('running', 'waiting') for r in store['runs'].values() if isinstance(r, Mapping))}
    jobs = dict(batch['jobs'])
    key = job['job_id']
    rule = next((r for r in (job.get('rules') or ()) if r['id'] == terminal.get('rule_id')), None)
    view = _view(job, rule) if rule else job
    matched = (not job.get('rules') or rule is not None) and run_matches_definition(view, {**terminal, 'cancel_requested_at': 0})
    eligible = (matched and terminal.get('cancel_reason') == watchdog.STALL_CODE and terminal['status'] == 'failed' and not terminal.get('makeup_for')
                and not (terminal.get('watchdog') or {}).get('manual_cancelled_at')
                and job.get('status') in ('active', 'completed') and (rule is None or rule.get('enabled'))
                and terminal.get('trigger') not in ('failure_investigation', 'workflow_adoption'))
    intents = list(jobs.get(key, ()))
    if eligible and not any(row['run_id'] == terminal['run_id'] for row in intents):
        intent = {field: terminal.get(field) for field in ('run_id', 'rule_id', 'scheduled_for',
                                                           'event_source', 'event_batch', 'effect_policy')}
        intents.append({**intent, 'definition_generation': definition_generation(view)})
    jobs[key] = intents
    store['stall_batch'] = {**batch, 'jobs': jobs}
    if matched and view['schedule']['kind'] == 'at' and terminal['trigger'] in ('due', 'stall_makeup') and not eligible:
        return merge_rule_view(job, {**view, 'status': 'paused', 'paused_reason': 'one_shot_finished',
                                     'paused_at': now, 'next_run_at': 0., 'updated_at': now})
    if (matched and job.get('status') == 'active' and view.get('schedule', {}).get('kind') in ('every', 'cron')
            and 0 < float(view.get('next_run_at') or 0) <= now):
        view = {**view, 'next_run_at': compute_next_run(view['schedule'], after=now), 'updated_at': now}
        return merge_rule_view(job, view)
    return job


def shared_stall_quorum(batch):
    return len(batch['jobs']) >= max(watchdog.SHARED_MIN_COUNT, batch['running'] * watchdog.SHARED_MIN_PERCENT / 100)


def register_shared_decisions(store, now):
    from .monitor_attention import queue_shared_decision, update_attention_due

    previous = store.get('shared_stalls') or {}
    batch = store.get('stall_batch') or {}
    if (previous.get('count') != watchdog.ESCALATION_COUNT - 1 or not batch or batch.get('shared_decision')
            or not shared_stall_quorum(batch) or not set(previous['jobs']).intersection(batch['jobs'])):
        return
    batch['shared_decision'] = True
    for key in batch['jobs']:
        job = store['jobs'].get(key)
        if job and job.get('status') not in ('deleted', 'paused'):
            selected = queue_shared_decision(job, now)
            if selected is not job:
                store['jobs'][key] = selected
                update_attention_due(store, selected, now)


def close_batch(store, now):
    from .repository import _reserved_run

    batch = store.get('stall_batch') or {}
    if not batch.get('until') or batch['until'] > now:
        return False
    jobs = batch['jobs']
    shared = shared_stall_quorum(batch)
    # 一页只能核验有限轮次。其余同一批到期身份尚在取第二次样本时，不先放行一部分补跑。
    # 页内锁争用可能依次错过首次观察和二次确认；重试时刻不改变原观察所属窗口。
    opened = batch.get('opened_at', batch['until'])
    horizon = opened + 2 * watchdog.STALL_WINDOW_SECONDS + watchdog.SHARED_WINDOW_SECONDS
    if not shared and now < horizon:
        candidates = set(jobs)
        for r in store['runs'].values():
            if not isinstance(r, Mapping) or r.get('status') not in ('running', 'waiting'):
                continue
            watch = r.get('watchdog') or {}
            observation = watch.get('deferred_check_at') or watch.get('check_at', 0)
            if watch.get('state') != 'waiting' and 0 < observation <= horizon:
                candidates.add(r['job_id'])
        if len(candidates) >= max(watchdog.SHARED_MIN_COUNT, batch['running'] * watchdog.SHARED_MIN_PERCENT / 100):
            store['stall_batch'] = {**batch, 'until': max(now + 1, min(horizon, now + watchdog.SHARED_WINDOW_SECONDS))}
            return True
    previous = store.get('shared_stalls') or {}
    if not shared:
        store.pop('shared_stalls', None)
    if shared:
        same = previous and any((store['jobs'].get(key, {}).get('attention') or {}).get('self_heal', {}).get(
            'consecutive', 0) > 1 for key in previous['jobs'] if key in jobs)
        count = 1 + (previous['count'] if same else 0)
        store['shared_stalls'] = {'count': count, 'last_at': now, 'jobs': sorted(jobs)}
    for key, intents in jobs.items():
        job = store['jobs'].get(key)
        if not job or job['status'] in ('paused', 'deleted'):
            continue
        if shared:
            continue
        for intent in intents:
            rule = next((r for r in (job.get('rules') or ()) if r['id'] == intent['rule_id']), None)
            if job.get('rules') and (not rule or not rule.get('enabled')):
                continue
            view = _view(job, rule) if rule else job
            if definition_generation(view) != intent['definition_generation']:
                continue
            import hashlib
            digest = hashlib.sha256(('scheduler-makeup:' + intent['run_id']).encode()).hexdigest()
            delay = int(digest[:8], 16) % (watchdog.MAKEUP_JITTER_SECONDS + 1)
            makeup = _reserved_run(view, trigger='stall_makeup', scheduled_for=intent['scheduled_for'],
                                   dispatch_after=now + delay, now=now)
            stable_id = 'srun_' + digest[:32]
            if makeup['execution']['mode'] == 'isolated':
                makeup['thread_id'] = 'thread-' + stable_id
            makeup.update(run_id=stable_id, makeup_for=intent['run_id'])
            if intent.get('effect_policy'):
                makeup['effect_policy'] = intent['effect_policy']
            if intent['event_source']:
                makeup.update(event_source=intent['event_source'], event_batch=intent['event_batch'])
            store['runs'][makeup['run_id']] = makeup
    store.pop('stall_batch', None)
    return True
