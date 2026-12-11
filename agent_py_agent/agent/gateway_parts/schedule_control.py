# LLM: /schedule只读当前owner原job/run；群中所有创建者可见，写入统一按宿主actor/实时成员证明与原版本CAS授权。
# 模块用途: 查询监控、规则和最近三次历史，并原地暂停、恢复、试跑和改通知，不创建替代任务。
from __future__ import annotations

import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..conversation.control_commands import ConversationControlResult
from ..scheduler.repository import SchedulerRepositoryError, SchedulerStateError
from ..scheduler.schedule import ScheduleValidationError, _canonical_zone_name
from ..user_space.group_authorization import GroupAuthorizationError
from ..user_space.owner_resolver import OwnerIdentity
from .schedule_diagnostics import ScheduleOwnerChanged, schedule_arguments, schedule_failure


# LLM: 当前空间只取认证scope解析的唯一owner；群内所有创建者可见，私人不跨扫群，显示名不决定写授权。
# 函数用途: 读取当前助手空间的监控及创建者展示，不跨owner扫描或建立第二任务索引。
def visible_monitors(agent, scope, *, include_deleted=False):
    from ..scheduler.creator_access import creator_display_rows
    from .control_service import _request_agent_for_scope

    owner_agent = _request_agent_for_scope(agent, scope)
    repository = getattr(owner_agent, 'scheduler_repository', None)
    if repository is None:
        return [], []
    jobs, errors = repository.list_jobs(include_deleted=include_deleted)
    if repository.owner['kind'] == 'group':
        from ..scheduler.creator_migration import unmanaged_monitor_ids
        if unmanaged_monitor_ids(repository):
            errors.append('SCHEDULER_CREATOR_UNRESOLVED')
    return [(repository, job) for job in creator_display_rows(owner_agent, jobs)], errors


# LLM: 状态只读当前owner监控且与列表同范围；读取失败显示unknown，不能默认为零或跨空间总数。
# 函数用途: 为 /status 提供监控数、运行规则数及暂停数。
def monitor_counts(agent, scope):
    try:
        from .control_service import _request_agent_for_scope
        owner_agent = _request_agent_for_scope(agent, scope)
        repository = getattr(owner_agent, 'scheduler_repository', None)
        rows, errors = visible_monitors(owner_agent, scope)
        runs, run_errors, orphan_count = _visible_monitor_runs(repository, rows)
        return _monitor_count_facts([job for _repo, job in rows], errors, runs, run_errors, orphan_count)
    except SchedulerStateError as exc:
        return {'unavailable': True, 'load_error_codes': [exc.error_code]}
    except (OSError, ValueError, AttributeError, SchedulerRepositoryError):
        return {'unavailable': True}


def snapshot_monitor_counts(home):
    """读取当前 owner 的同代监控和在途规则，跳过创建人显示名及历史执行账。"""
    from ..scheduler.creator_migration import has_creator
    from ..scheduler.repository import SchedulerRepository

    try:
        repository = SchedulerRepository(
            home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind,
            owner_id=home.owner_id, initialize_storage=False,
        )
        store = repository._store_snapshot(readonly=True, include_clock=False, asset_lock=False)
        jobs, errors = repository._valid_jobs(store)
        runs, run_errors = repository._valid_runs(store)
        visible = [job for job in jobs if job['status'] != 'deleted']
        if repository.owner['kind'] == 'group' and any(not has_creator(repository, job) for job in visible):
            errors.append('SCHEDULER_CREATOR_UNRESOLVED')
        runs, run_errors, orphan_count = _monitor_run_facts(jobs, visible, runs, run_errors)
        return _monitor_count_facts(visible, errors, runs, run_errors, orphan_count)
    except SchedulerStateError as exc:
        return {'unavailable': True, 'load_error_codes': [exc.error_code]}
    except (OSError, TypeError, ValueError, AttributeError, SchedulerRepositoryError) as exc:
        return {'unavailable': True, 'load_error_codes': [type(exc).__name__]}


def _monitor_count_facts(jobs, errors, runs, run_errors, orphan_count):
    from ..scheduler.monitor_attention import monitor_attention_facts

    runs_known = not run_errors
    return {
        'total': len(jobs), 'active': sum(job['status'] == 'active' for job in jobs),
        'paused': sum(job['status'] == 'paused' for job in jobs),
        'completed': sum(_completed_monitor(job) for job in jobs),
        'job_counts_known': not errors, 'run_counts_known': runs_known, 'orphan_run_count': orphan_count,
        'running_rules': sum(run['status'] == 'running' for run in runs) if runs_known else None,
        'queued_rules': sum(run['status'] in {'queued', 'claimed'} for run in runs) if runs_known else None,
        'waiting_rules': sum(run['status'] == 'waiting' for run in runs) if runs_known else None,
        'load_error_codes': sorted(set(errors + run_errors)),
        'attention': monitor_attention_facts(jobs),
    }


# LLM: 查询含同群创建者，写入核原creator；恢复/试跑/改通知须持群能力锁，停止取消不依赖新建授权。
# 函数用途: 展示监控及历史并控制未来执行，异常提供可行动原因而不是要求用户刷新。
def execute_schedule_control(agent, command, scope):
    started, operation, stage = time.monotonic(), 'invalid', 'arguments'
    try:
        operation, identifier, parts = schedule_arguments(command.value)
        stage = 'query'
        rows, errors = visible_monitors(agent, scope, include_deleted=operation == 'delete')
        if not parts:
            text = '\n'.join(f"监控名（{job.get('alias',job['job_id'])}）：{job['name'][:70]}  {_state(job)}  创建者:{job['creator_display']}  last:{_time(job.get('last_run_at'),agent)}" for _repo, job in rows)
            return _result(True, _space_label(scope) + '\n' + (text or ('暂无可确认归属的监控。' if errors else '暂无监控。')) + _query_notice(errors), {'total':len(rows), 'load_error_codes':errors})
        matches = [(repo,job) for repo,job in rows if identifier in {job['job_id'],job.get('alias')}]
        if len(matches) != 1:
            return _result(False,'当前空间没有唯一匹配的监控，请用完整 job_id 查询。'+_query_notice(errors),
                           {'load_error_codes':errors}, code='SCHEDULER_NOT_FOUND')
        repo, job = matches[0]
        if operation == 'history':
            stage = 'history'
            from ..scheduler.monitor_attention import round_decision_text, uncertain_overflow_text
            history, failures = repo.history(job_id=job['job_id'], limit=3)
            # 结果未确认的轮次带上 /schedule settle 记录的裁决（或"待裁决"），两个渠道同一行文；
            # 跳过的轮次（如退避跳过）没有投递，如实标“未投递”，不写“未知”。
            text = '\n'.join(f"{_time(run.get('started_at') or run.get('scheduled_for'),agent)}  {run.get('rule_id') or 'rule1'}  {run['status']}  投递:{run.get('delivery_status') or ('未投递（本轮跳过）' if run['status'] == 'skipped' else '未知')}{round_decision_text(job, run)}" for run in history)
            overflow_note = uncertain_overflow_text(job)
            if overflow_note:
                text = f"{text}\n{overflow_note}" if text else overflow_note
            return _result(True, _space_label(scope) + '\n最近3次执行：\n'+(text or '暂无执行历史。')+_query_notice(failures), {'load_error_codes':failures})
        if operation == 'shadow':
            stage = 'shadow'
            from ..scheduler.monitor_shadow import shadow_rounds_text
            text = shadow_rounds_text(agent, repo, job['job_id'])
            return _result(True, _space_label(scope) + f"\n监控名（{job.get('alias', job['job_id'])}）影子运行：\n" + text,
                           {'job_id': job['job_id']})
        if operation not in {'get', 'history', 'execution', 'delete', 'cancel', 'takeover', 'recover'}:
            from ..scheduler.control import authorize_job
            owner_agent = _control_agent(agent, repo)
            authorize_job(repo, job, _control_actor(owner_agent, scope), home_root=owner_agent.home_paths.root,
                          agent=owner_agent, operation=operation,
                          host_foreground_interactive=_foreground_admin_scope(owner_agent, scope))
        if operation not in {'get', 'history'}:
            stage = 'control'
        if operation == 'settle':
            facts = settle_monitor_occurrence(_control_agent(agent, repo), repo, job, parts[2],
                                              int(parts[3]) if len(parts) == 4 else None,
                                              channel=str(getattr(scope, 'channel', '') or 'slash_command'))
            return _result(facts['ok'], facts['text'], facts, **({} if facts['ok'] else {'code': facts['error_code']}))
        if operation in {'delete', 'takeover', 'execution', 'cancel', 'recover'}:
            from ..scheduler.control import (
                cancel_monitor,
                delete_monitor,
                inspect_monitor_execution,
                recover_monitor,
                takeover_notifications,
            )
            owner_agent = _control_agent(agent, repo)
            actor = _control_actor(owner_agent, scope)
            if operation in {'execution', 'recover'}:
                facts = (inspect_monitor_execution(owner_agent, repo, job['job_id'], actor=actor) if operation == 'execution'
                    else recover_monitor(owner_agent, repo, job['job_id'], job['version'], actor=actor,
                        host_foreground_interactive=_foreground_admin_scope(owner_agent, scope)))
                text = '\n'.join(f"{row['rule_id']} {row['run_id']}：{row['status']}；任务:{row['task_status']}；取消:{'已请求' if row['cancel_requested'] else '未请求'}"
                    for row in facts['runs'])
                return _result(True, ('已重新核对原执行；未启动新工作。\n' if operation == 'recover' else '当前执行：\n') + (text or '暂无当前执行。'), facts)
            if operation in {'delete', 'cancel'}:
                handler = delete_monitor if operation == 'delete' else cancel_monitor
                facts = handler(owner_agent, repo, job['job_id'], job['version'], actor=actor,
                    host_foreground_interactive=_foreground_admin_scope(owner_agent, scope))
                message = ('已删除监控；后续运行已停止，当前执行已停止。' if facts['cancellation_status'] == 'stopped'
                    else '已删除监控；后续运行已停止，当前执行已请求取消，等待准确收口。')
                if operation == 'cancel':
                    message = ('当前执行已停止；未来计划保留。' if facts['cancellation_status'] == 'stopped' else '当前执行已请求取消，等待准确收口；未来计划保留。')
                if facts['load_error_codes']:
                    message = ('已删除监控；未来运行已停止，当前执行记录不完整，取消或停止尚未确认。' if operation == 'delete'
                        else '当前执行记录不完整，取消或停止尚未确认；未来计划保留。')
                return _result(True, message, {**facts, 'job_id': job['job_id'], 'version': facts['job']['version']})
            if scope.metadata.get('channel_chat_type') not in {'p2p', 'private'}:
                from ..conversation.host_actor import HostActorError
                raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
            updated = takeover_notifications(owner_agent, repo, job['job_id'], job['version'], actor)
            return _result(True, '已接管后续触发的通知到当前管理员私聊；已预留或正在执行的运行保持原通知目标和原执行者。',
                {'job_id': job['job_id'], 'version': updated['version'], 'notification_binding_version': updated['notification_binding']['version']})
        if operation == 'run':
            with _new_monitor_work_guard(agent, repo, scope, operation):
                from ..scheduler.control import reserve_requested_run
                run = reserve_requested_run(agent, repo, job['job_id'], rule_id=parts[2] if len(parts)>2 else '')
            return _result(True,f"已排队：{job['name']} {run.get('rule_id') or 'rule1'}。", {'run_id':run['run_id']})
        creator_display = job['creator_display']
        with _new_monitor_work_guard(agent, repo, scope, operation):
            job = {**_apply_monitor_control(repo, job, operation, parts), 'creator_display': creator_display}
        from .asset_view_control import clean_view_text, fit_im_message

        safe_job_name = clean_view_text(str(job['name'])) or str(job['name'])
        safe_creator = clean_view_text(str(job.get('creator_display', '身份待核验'))) or '身份待核验'
        text = f"监控名（{job.get('alias',job['job_id'])}）：{safe_job_name}  run次数:{job.get('run_count','未知')}  status:{_state(job)}  创建者:{safe_creator}"
        if operation == 'get':
            from ..conversation.channels import supports_transcript_delivery

            surface = 'local' if supports_transcript_delivery(scope.channel) else 'im'
            detail, facts = _monitor_detail(agent, repo, job, surface=surface)
            body = fit_im_message(_space_label(scope) + '\n' + text + '\n' + detail, surface=surface)
            return _result(True, body, {'job_id': job['job_id'], 'version': job['version'], **facts})
        rules = job.get('rules') or [{'id':'rule1','name':job['name'],'use_llm':True,'enabled':True}]
        text += '\n' + '\n'.join(f"{r['id']}：{r['name'][:80]}（{'LLM' if r['use_llm'] else 'NO'}）{' stop' if not r['enabled'] else ''}" for r in rules)
        text += f"\n通知:{job['delivery']['mode']}（更改只影响后续运行；暂停不终止已开工的规则）"
        return _result(True,_space_label(scope)+'\n'+text,{'job_id':job['job_id'],'version':job['version']})
    except GroupAuthorizationError as exc:
        return _result(False, str(exc), code=exc.error_code)
    except (OSError, ValueError, AttributeError, KeyError, SchedulerRepositoryError, ScheduleValidationError) as exc:
        return schedule_failure(exc, scope, operation=operation, stage=stage, started=started)


# LLM: 群能力锁覆盖实际 reserve/update，不能只在前面的授权预检时持有；停止、取消、删除、恢复核对都不申请新能力。
# 函数用途: 为人工恢复/试跑/通知修改绑定当前认证 actor，非群与只读保持原行为。
def _new_monitor_work_guard(agent, repository, scope, operation):
    if repository.owner['kind'] != 'group' or operation not in {'resume', 'run', 'notify'}:
        return nullcontext()
    from ..user_space.group_authorization_context import group_capability_guard
    owner_agent = _control_agent(agent, repository)
    actor = _control_actor(owner_agent, scope)
    return group_capability_guard(owner_agent, 'monitors.create', thread_id=actor.source_thread_id, actor=actor)


# LLM: 仅输出仓库结构化失败的存在事实，不泄露未授权旧任务名或其它创建人；部分查询不能伪装完整空表。
# 函数用途: 提示监控读取不完整或旧归属未确认，避免误报没有任务。
def _query_notice(errors):
    if not errors:
        return ''
    return '\n部分记录无法核验或旧创建人尚未确认；已读取的当前空间监控如上，请管理员核对归属与账本。'


# LLM: 状态只根据 job.status，不用名称或回复判断运行；running 表示计划已开启，规则实际开工另有统计。
# 函数用途: 将监控生命周期投影成用户约定的两种计划状态。
def _state(job):
    return 'running' if job['status']=='active' else 'stop'


def _monitor_owner_context(agent, repository):
    owner_agent = agent
    if getattr(agent, 'scheduler_repository', None) is not repository:
        try:
            owner_agent = _control_agent(agent, repository)
        except Exception:
            owner_agent = agent
    home_dir = getattr(getattr(owner_agent, 'home_paths', None), 'owner_home_dir', None)
    root = Path(repository.root).absolute()
    if home_dir is not None and getattr(owner_agent, 'scheduler_repository', None) is repository:
        return owner_agent, Path(home_dir).absolute()
    if root.name == 'scheduler' and root.parent.name == 'data':
        return owner_agent, root.parent.parent
    if root.name == 'scheduler':
        return owner_agent, root.parent
    return owner_agent, (Path(home_dir).absolute() if home_dir is not None else None)


def _collect_monitor_used_refs(owner_home, job) -> tuple[dict[str, list[str]], list[str]]:
    from ..assets.monitor_adapter import (
        _read_object,
        _scheduler_skill_ids,
        _target_refs,
        monitor_asset_refs,
    )

    binding = None
    if owner_home is not None:
        try:
            binding = _read_object(owner_home, ('data', 'monitors', str(job['job_id']) + '.json'))
        except (OSError, ValueError, TypeError):
            binding = None
    base_refs = binding.get('refs') if isinstance(binding, dict) and isinstance(binding.get('refs'), dict) else None
    refs = monitor_asset_refs(job, base_refs)
    target_workflows = [asset_id for kind, asset_id in _target_refs(job) if kind == 'workflow']
    for rule in job.get('rules') or ():
        if not isinstance(rule, dict):
            continue
        for kind, asset_id in _target_refs(rule):
            key = kind + 's'
            refs[key] = list(dict.fromkeys([*refs.get(key, []), asset_id]))
            if kind == 'workflow':
                target_workflows.append(asset_id)
        if isinstance(rule.get('skill_refs'), list) and rule['skill_refs']:
            refs['skills'] = list(dict.fromkeys([*refs.get('skills', []), *_scheduler_skill_ids(rule['skill_refs'])]))
    if isinstance(binding, dict) and isinstance(binding.get('metadata'), dict):
        for tkey in ('execution_target', 'base_target'):
            btarget = binding['metadata'].get(tkey)
            if isinstance(btarget, dict):
                for kind, asset_id in _target_refs({'execution_target': btarget}):
                    key = kind + 's'
                    refs[key] = list(dict.fromkeys([*refs.get(key, []), asset_id]))
                    if kind == 'workflow' and not target_workflows:
                        target_workflows.append(asset_id)
    return refs, list(dict.fromkeys(target_workflows))


# LLM: 详情只读原 job、描述旁路与被引用资产的轻量定义/描述首行；顺序固定：监控描述（本机全量/IM 按 max_im_chars 截断）、
#   用了（各引用资产的类型/名称/描述首行）、目标工作流步骤（上限 8 行）、创建依据、规则、执行目标、前后置检查、通知。
#   不向用户打印逻辑版本或"第N版"等版本噪音，存储与返回 details 的内部字段保持不变。
# 函数用途: 生成 /schedule <ID> 详情正文（首行之后的部分）及结构化事实。
def _monitor_detail(
    agent,
    repository,
    job,
    *,
    surface='local',
    max_im_chars=1500,
    max_workflow_steps=8,
    max_im_used_assets=16,
    max_im_rules=12,
):
    from ..assets.asset_description import description_view
    from ..scheduler.monitor_state import (
        declared_rule_uses,
        declared_uses,
        monitor_logic_version,
        read_description_block,
    )
    from .asset_view_control import (
        clean_view_text,
        format_used_asset_label,
        format_workflow_step_lines,
        resolve_owner_asset_catalog,
        step_asset_refs,
        trim_description_for_surface,
    )

    view = description_view(read_description_block(repository.root, job['job_id'], owner=repository.owner))
    logic_version = monitor_logic_version(job)
    owner_agent, owner_home = _monitor_owner_context(agent, repository)
    refs, target_workflows = _collect_monitor_used_refs(owner_home, job)
    lookup = resolve_owner_asset_catalog(
        owner_agent, owner_home,
        workflow_ids=refs.get('workflows', ()),
        script_ids=refs.get('scripts', ()),
        skill_refs=refs.get('skills', ()),
    )

    lines = []
    desc_text = trim_description_for_surface(view['text'], surface=surface, max_im_chars=max_im_chars)
    lines.append(f'描述：{desc_text}' if desc_text else '描述：暂无描述')

    used_items = [
        f"- {format_used_asset_label(kind, asset_id, asset_lookup=lookup)}"
        for kind, key in (('workflow', 'workflows'), ('script', 'scripts'), ('skill', 'skills'))
        for asset_id in refs.get(key, ())
    ]
    if not used_items:
        lines.append('用了：无')
    else:
        shown_used = used_items[:max_im_used_assets] if surface == 'im' else used_items
        lines.append('用了：')
        lines.extend(shown_used)
        if len(shown_used) < len(used_items):
            lines.append(f'…共 {len(used_items)} 项')

    target_defs = [(wid, info) for wid in target_workflows
                   if isinstance(info := lookup('workflow', wid), dict) and info.get('steps')]
    if target_defs:
        extra_wf, extra_sc, extra_sk = list(refs.get('workflows', ())), list(refs.get('scripts', ())), list(refs.get('skills', ()))
        for _wid, info in target_defs:
            step_refs = step_asset_refs(list(info['steps'])[:max_workflow_steps])
            extra_wf.extend(step_refs['workflows'])
            extra_sc.extend(step_refs['scripts'])
            extra_sk.extend(step_refs['skills'])
        step_lookup = resolve_owner_asset_catalog(
            owner_agent, owner_home,
            workflow_ids=extra_wf, script_ids=extra_sc, skill_refs=extra_sk,
        )
        multi_targets = len(target_defs) > 1
        for _wid, info in target_defs:
            lines.append(f"步骤（{info['name']}）：" if multi_targets else '步骤：')
            lines.extend(format_workflow_step_lines(
                info['steps'], edges=info.get('edges') or (),
                asset_lookup=step_lookup, max_lines=max_workflow_steps,
            ))

    if job.get('creation_basis'):
        lines.append(f"创建依据：{clean_view_text(str(job['creation_basis']))}")
    composite = bool(job.get('rules'))
    rules = job.get('rules') or [{**job, 'id': 'rule1', 'use_llm': True, 'enabled': True}]
    rule_uses = declared_rule_uses(job) if composite else {'rule1': declared_uses(job)}
    shown_rules = rules[:max_im_rules] if surface == 'im' else rules
    for rule in shown_rules:
        uses = rule_uses.get(rule['id']) or []
        rule_name = clean_view_text(str(rule.get('name') or ''))[:80]
        lines.append(f"{rule['id']}：{rule_name}（{'LLM' if rule['use_llm'] else 'NO'}）{' stop' if not rule['enabled'] else ''}"
                     f"  时间：{_schedule_text(rule.get('schedule') or {}, agent)}"
                     f"  引用：{'、'.join(item['kind'] + ':' + item['id'] for item in uses) or '无'}")
    if len(shown_rules) < len(rules):
        lines.append(f'…共 {len(rules)} 条规则')
    if composite and declared_uses(job):
        lines.append('监控级引用：' + '、'.join(item['kind'] + ':' + item['id'] for item in declared_uses(job)))
    from ..assets.descriptor import execution_target_label

    hidden_rules = rules[len(shown_rules):]
    lines.append('执行目标：' + _per_rule(shown_rules, composite, lambda row: execution_target_label(row.get('execution_target')),
                                     '无（由模型按提示词执行）', hidden_rules))
    lines.append('前置检查：' + _per_rule(shown_rules, composite, lambda row: _precheck_text(row.get('precheck')), '无', hidden_rules)
                 + '；后置检查：' + _per_rule(shown_rules, composite, lambda row: _postcheck_text(row.get('postcheck')), '无',
                                         hidden_rules))
    lines.append(f"通知:{job['delivery']['mode']}（更改只影响后续运行；暂停不终止已开工的规则）")
    from ..scheduler.monitor_shadow import shadow_status_line
    shadow = shadow_status_line(agent, repository, job['job_id'])
    if shadow:
        lines.append(clean_view_text(shadow))
    return '\n'.join(lines), {'logic_version': logic_version, 'description_revision': view['revision']}


# LLM: 单任务直接给值；复合监控按规则编号逐条列出，全部为空时给统一缺省文案。IM 只列前几条规则时，
# 未列出的规则也参与"是否全空"的判断，避免把有设置的监控说成"无"。
# 函数用途: 把每条规则的一项设置拼成一行摘要。
def _per_rule(rules, composite, render, empty, hidden=()):
    values = [(rule['id'], render(rule)) for rule in rules]
    if not any(text for _identifier, text in values) and not any(render(rule) for rule in hidden):
        return empty
    if not composite:
        return values[0][1]
    text = '；'.join(f"{identifier}→{text or '无'}" for identifier, text in values)
    return text + (f'；其余 {len(hidden)} 条规则略' if hidden else '')


# LLM: 只显示工具名，不回显参数正文（参数可能含路径或查询条件）。
# 函数用途: 生成前置检查摘要。
def _precheck_text(precheck):
    return str(precheck.get('tool_name') or '已启用') if isinstance(precheck, dict) else ''


# LLM: 只统计产物规则条数，不回显路径。
# 函数用途: 生成后置检查摘要。
def _postcheck_text(postcheck):
    if not isinstance(postcheck, dict):
        return ''
    count = len(postcheck.get('artifacts') or [])
    return f'{count} 项产物检查' if count else '已启用'


# LLM: 只按原 schedule 结构展示，不重新计算下次时间；at 按部署时区显示，事件订阅不展开来源身份。
# 函数用途: 把计划转成人能读的时间说明。
def _schedule_text(schedule, agent):
    kind = schedule.get('kind')
    if kind == 'every':
        seconds = int(schedule.get('every_seconds') or 0)
        for unit, size in (('天', 86400), ('小时', 3600), ('分钟', 60)):
            if seconds >= size and seconds % size == 0:
                return f'每 {seconds // size} {unit}'
        return f'每 {seconds} 秒'
    if kind == 'cron':
        return f"cron {schedule.get('expression')}（{schedule.get('timezone') or 'UTC'}）"
    if kind == 'at':
        from ..scheduler.schedule import parse_instant
        try:
            return '一次 ' + _time(parse_instant(schedule.get('at')).timestamp(), agent)
        except (ScheduleValidationError, ValueError, TypeError):
            return '一次'
    if kind == 'event_source':
        return '群消息订阅'
    return '未知'


# LLM: 统计只读当前认证owner唯一仓库；空job仍校验run，孤儿不计作正常零，不跨owner扫描或变更任何状态。
# 函数用途: 返回当前空间活动规则、原诊断和已证孤儿数量，不修复或启动孤儿。
def _visible_monitor_runs(repository, visible):
    if repository is None:
        return [], [], 0
    if any(repo.owner != repository.owner for repo, _job in visible):
        raise ScheduleOwnerChanged('监控 owner 已变化')
    store = repository._store_snapshot(readonly=True)
    rows, failures = repository._valid_runs(store)
    jobs, job_errors = repository._valid_jobs(store)
    return _monitor_run_facts(jobs, [job for _repo, job in visible], rows, failures + job_errors)


def _monitor_run_facts(jobs, visible, rows, failures):
    known_ids = {job['job_id'] for job in jobs}
    visible_ids = {job['job_id'] for job in visible}
    orphan_count = sum(run['job_id'] not in known_ids for run in rows)
    errors = list(failures)
    if orphan_count:
        errors.append('SCHEDULER_RUN_JOB_UNAVAILABLE')
    return [run for run in rows if run['job_id'] in visible_ids], errors, orphan_count


# LLM: 结束必须来自一次性规则及原终态记录，用户主动暂停不能被展示成已完成。
# 函数用途: 区分已结束的一次性监控和普通暂停计划。
def _completed_monitor(job):
    rules=job.get('rules')
    if rules:
        return all(rule['schedule']['kind']=='at' and not rule['enabled'] and rule.get('last_run_status')=='done' for rule in rules)
    return job['status']=='paused' and job['schedule']['kind']=='at' and job.get('last_run_status')=='done'


# LLM: 时间来自原 run/job，时区复用调度同一解析，空配置表示本机时区；不以当前时间补造执行。
# 函数用途: 按部署时区显示最近开工及历史时间。
def _time(value,agent):
    return datetime.fromtimestamp(float(value), ZoneInfo(_canonical_zone_name(agent.config.timezone))).strftime('%m-%d %H:%M:%S') if value else '暂无'


# LLM: 查询与控制返回结构化错误和原 job/run ID；展示不作为状态写入或执行授权。
# 函数用途: 统一确定性 schedule 控制回执。
def _result(ok,text,details=None,*,code=''):
    return ConversationControlResult('schedule',ok,text,details=details,error_code=code)


# LLM: 所有变更走原 version CAS，来源和已预留 run 不改；通知字段不从 prompt 推断。
# 函数用途: 对原监控应用明确暂停、恢复或通知设置，其它操作只读。
def _apply_monitor_control(repository,job,operation,parts):
    if operation in {'pause','resume'} and len(parts)==3:
        from ..scheduler.monitor_state import rule_enable_patch
        updated=repository.update_job(job['job_id'],patch=rule_enable_patch(job,parts[2],operation=='resume'),expected_version=job['version'])
        return repository.resume_job(job['job_id'],expected_version=updated['version']) if operation=='resume' else updated
    if operation=='pause':
        return repository.pause_job(job['job_id'],expected_version=job['version'])
    if operation=='resume':
        return repository.resume_job(job['job_id'],expected_version=job['version'])
    if operation=='notify':
        if len(parts)!=3 or parts[2] not in {'origin','local','none'}:
            raise ScheduleValidationError('用法：/schedule notify job01 origin|local|none')
        return repository.update_job(job['job_id'],patch={'delivery':{'mode':parts[2]}},expected_version=job['version'])
    return job


# LLM: 当前空间控制只加载原Repository所属的准确owner；权限另由共同授权门核对，不借本机管理员或其它群Agent。
# 函数用途: 取得当前owner原监控的执行资源宿主，供授权与整树停止使用。
def _control_agent(base, repository):
    from .request_worker import _resolve_request_agent_for_owner
    if getattr(base, 'scheduler_repository', None) is repository:
        return base
    owner = repository.owner
    identity = OwnerIdentity(owner['provider'], owner['kind'], owner['id'].split('/')[-1])
    candidate = _resolve_request_agent_for_owner(base, identity)
    if candidate.scheduler_repository.owner != repository.owner:
        raise ScheduleOwnerChanged('监控 owner 已变化')
    return candidate


def _foreground_admin_scope(agent, scope):
    """命令入口只接受认证后的本机通道或当前管理员私人绑定。"""
    from ..user_space.admin_channel_identity import find_admin_channel_identity
    home = getattr(agent, 'home_paths', None)
    owner = getattr(scope, 'resolved_owner', None)
    if (home is None or owner is None or (home.owner_provider, home.owner_kind, home.owner_id) != ('local', 'main', 'local/main')
            or (owner.provider, owner.owner_kind, owner.owner_id) != ('local', 'main', 'main')):
        return False
    if scope.channel in {'tui', 'cli', 'local', 'terminal', 'gateway-cli'}:
        return True
    return (scope.metadata.get('channel_chat_type') in {'p2p', 'private'}
            and find_admin_channel_identity(home.root, scope.channel, scope.user_id) is not None)


# LLM: slash actor只取认证scope与原ThreadStore；缺线程只按已解析owner创建准确入口绑定，不消费正文、名称或模型参数。
# 函数用途: 给共用控制服务提供准确入口身份；必要时写原线程绑定，本地控制保持无IM actor。
def _control_actor(agent, scope):
    from types import SimpleNamespace

    from ..conversation.channels import supports_transcript_delivery
    from ..conversation.host_actor import HostActorError, actor_from_scope
    if supports_transcript_delivery(scope.channel):
        return None
    thread, error = agent.conversation_store.threads.resolve_report(channel=scope.channel,
        channel_conversation_id=scope.conversation_id, channel_user_id=scope.user_id)
    if error:
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_INVALID')
    if thread is None:
        thread = agent.conversation_store.threads.get_or_create({'channel': scope.channel,
            'channel_conversation_id': scope.conversation_id, 'channel_user_id': scope.user_id,
            'canonical_user_id': scope.user_id, 'owner_id': agent.home_paths.owner_id,
            'owner_home': str(agent.home_paths.owner_home_dir)})
    return actor_from_scope(agent, SimpleNamespace(channel=scope.channel,
        channel_conversation_id=scope.conversation_id, channel_user_id=scope.user_id),
        thread.thread_id, str(scope.metadata.get('channel_message_id') or 'schedule-control'))


# LLM: 空间名称只展示已解析owner身份；不把显示文字作为路由或权限来源，未知不猜管理员/群。
# 函数用途: 为列表、详情和历史明确当前助手空间，避免误认为跨群个人汇总。
def _space_label(scope):
    owner = getattr(scope, 'resolved_owner', None)
    if owner is None:
        return '监控空间：当前助手'
    if owner.owner_kind == 'group':
        return f'监控空间：当前群（{owner.provider}:{owner.owner_id}）'
    return '监控空间：本人私人助手'


# 用户可读的裁决词与 workflows settle_run 的 decision 一一对应。
SETTLE_WORDS = {'done': 'confirm_done', 'not_done': 'confirm_not_done', 'redo': 'redo'}


# 函数用途: 只读核对工作流运行是否存在（不建目录、不取锁）；崩溃轮次的派生编号可能从未创建。
def _occurrence_workflow_run(owner_home, workflow_run_id):
    from pathlib import Path

    from ..workflows.run_store import WorkflowRunStore
    try:
        return WorkflowRunStore(Path(owner_home)).load_run(workflow_run_id)
    except FileNotFoundError:
        return None


# 斜杠命令来自用户本人（TUI/飞书），redo 视为用户前台发起；多个待裁决轮次必须带序号，不替用户挑选。
# 函数用途: 处理 /schedule settle：对监控的一个未确认轮次记录裁决，工作流运行经 workflows settle_run 收口。
def settle_monitor_occurrence(agent, repository, job, word: str, number: int | None, *, channel: str = '') -> dict:
    from copy import deepcopy
    from pathlib import Path

    from ..scheduler.monitor_attention import clock_text, monitor_name
    from ..workflows.business_scope import WorkflowPolicyRefusal
    from ..workflows.engine import WorkflowEngine
    from ..workflows.run_store import SETTLE_DECISIONS, WorkflowRedoDecision

    attention = job.get('attention') if isinstance(job.get('attention'), dict) else {}
    open_items = [item for item in attention.get('uncertain', []) if isinstance(item, dict) and item.get('decision') is None]
    if not open_items:
        return {'ok': False, 'error_code': 'SCHEDULE_NO_UNSETTLED_OCCURRENCE',
                'text': '这个监控没有待裁决的未确认轮次。可以让我查看最近执行。'}
    listing = '；'.join(f"{index}. {clock_text(item['at'])} 运行 {item.get('workflow_run_id') or item.get('scheduler_run_id')}"
                       for index, item in enumerate(open_items, 1))
    if number is None and len(open_items) > 1 or number is not None and not 1 <= number <= len(open_items):
        return {'ok': False, 'error_code': 'SCHEDULER_ARGUMENTS_INVALID',
                'text': f"有 {len(open_items)} 个待裁决轮次：{listing}。请回复要处理的轮次序号和决定。"}
    item = open_items[(number or 1) - 1]
    decision = SETTLE_WORDS[word]
    redo, already = None, False
    home = agent.home_paths
    record = _occurrence_workflow_run(home.owner_home_dir, item['workflow_run_id']) if item.get('workflow_run_id') else None
    if item.get('workflow_run_id') and record is None:
        # 进程在本轮创建工作流运行之前就退出：没有可裁决的工作流运行，只在监控上记裁决；不能按原输入重做。
        if decision == 'redo':
            return {'ok': False, 'error_code': 'WORKFLOW_SETTLE_DECISION_INVALID',
                    'text': "这一轮在创建工作流运行之前就被打断（没有执行），不能按原输入重做；需要开启新一轮时，请回复「补跑一次」。"}
        item = {**item, 'workflow_run_id': ''}
    if item.get('workflow_run_id'):
        engine = WorkflowEngine(Path(home.owner_home_dir), owner_id=getattr(home, 'owner_id', ''))
        actor = {
            'actor_kind': 'user',
            'channel': channel or 'slash_command',
            'resolution_origin': 'user',
            'foreground_user': True,
        }
        try:
            if decision not in SETTLE_DECISIONS:
                raise ValueError('WORKFLOW_SETTLE_DECISION_INVALID')
            receipt = engine.settle_workflow_run(
                item['workflow_run_id'],
                decision,
                actor=actor,
                redo_decision=WorkflowRedoDecision.for_record(record) if decision == 'redo' else None,
            )
            if decision == 'redo':
                prior = (receipt.get('settlement') or {}).get('redo_run_id') if receipt.get('replayed') else ''
                if receipt.get('replayed'):
                    redo = {'workflow_run_id': prior or '', 'replayed': True}
                    if not prior:
                        redo.update(status='unknown', message='已记录重做决定，新运行的启动回执尚未确认。')
                else:
                    started = engine.run_workflow(
                        receipt['workflow_id'],
                        inputs=receipt.get('inputs') or {},
                        concurrency_policy='skip_if_running',
                    )
                    redo_id = str(getattr(started, 'workflow_run_id', '') or '')
                    if redo_id:
                        engine.record_redo_run(item['workflow_run_id'], redo_id)
                    redo = {'workflow_run_id': redo_id, 'status': str(getattr(started, 'status', '') or '')}
        except (WorkflowPolicyRefusal, ValueError, PermissionError, RuntimeError) as exc:
            code = exc.code if isinstance(exc, WorkflowPolicyRefusal) else str(exc)
            if code != 'WORKFLOW_RUN_NOT_UNSETTLED':
                next_action = (exc.details or {}).get('next_action') if isinstance(exc, WorkflowPolicyRefusal) else ''
                return {'ok': False, 'error_code': code, 'text': str(next_action or code)}
            already = True
    elif decision == 'redo':
        return {'ok': False, 'error_code': 'WORKFLOW_SETTLE_DECISION_INVALID',
                'text': "这一轮不是工作流运行，不能按原输入重做；需要开启新一轮时，请回复「补跑一次」。"}
    run_id = item.get('scheduler_run_id')

    def mark(current):
        changed = deepcopy(current.get('attention') or {})
        changed['uncertain'] = [{**entry, 'decision': 'settled_elsewhere' if already else decision, 'decided_at': time.time(), 'decided_via': channel or 'slash_command'}
                                if isinstance(entry, dict) and entry.get('scheduler_run_id') == run_id and entry.get('decision') is None
                                else entry for entry in changed.get('uncertain', [])]
        return {**current, 'attention': changed}

    repository.update_job_attention(job['job_id'], mark)
    words = {'confirm_done': '已记录为"已发生"', 'confirm_not_done': '已记录为"未发生/接受不确定"', 'redo': '已按原输入另起一次新运行'}
    text = f"监控「{monitor_name(job)}」{clock_text(item['at'])} 那一轮：{words[decision]}。"
    if already:
        text = f"监控「{monitor_name(job)}」{clock_text(item['at'])} 那一轮已经裁决过，本次未改动、未重做；已从待处理列表移除。"
    if redo:
        text += f"新运行 {redo.get('workflow_run_id') or '未启动'}（{redo.get('status') or '已受理'}）。"
    return {'ok': True, 'decision': decision, 'workflow_run_id': item.get('workflow_run_id', ''), 'redo': redo, 'text': text}
