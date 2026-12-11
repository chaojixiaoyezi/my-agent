# LLM: 运行时胶水：除标准库、叶子 shadow_policy 与守护执行池外，其余依赖都在函数内导入，不扩大急切导入环；
#   影子记录只在原调度账本写锁（_owned_store_write：配额→资产根→store.json）内读改写并核对本记录 revision，不建新锁；
#   模型调用只在守护工位里、任何锁之外发生；生产收尾路径（finish_run）零改动，结束的轮次从 S3 使用账（usage_rounds）只读取得。
# 模块用途: 监控影子运行：开始/查看/停止/回退、owner 维护拍里的取轮与比较、影子执行、达标自动切换与通知。
from __future__ import annotations

import json
import logging
import os
import stat
import time
import uuid
from contextvars import Context
from copy import deepcopy
from functools import partial
from pathlib import Path

from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from .shadow_policy import (
    ACTIVE_STATUSES,
    ANALYSIS_MODES,
    PURE_MODES,
    SCRIPT_MODES,
    SHADOW_ARCHIVE_RETENTION_SECONDS,
    SHADOW_COMPARE_QUEUE_ENTRIES,
    SHADOW_DIR_NAME,
    SHADOW_FACT_BODY_MAX_SIZE,
    SHADOW_NOTICE_LOG_ENTRIES,
    SHADOW_PENDING_COMPARE_MAX_SECONDS,
    SHADOW_RUN_LEASE_SECONDS,
    SHADOW_SEEN_RUN_IDS_ENTRIES,
    ShadowInputError,
    apply_round_outcome,
    check_effect_policies,
    compare_round,
    default_parity,
    default_step_policies,
    divergence_notice_due,
    effective_switch_policy,
    neutral_output,
    new_record,
    normalize_candidate,
    normalize_description_after_switch,
    normalize_parity,
    normalize_step_policies,
    normalize_switch_policy,
    parse_record,
    production_refers,
    restart_for_edit,
    rounds_lines,
    shadow_args,
    shadow_fact_value,
    status_line,
    status_view,
    switch_due,
)

_LOGGER = logging.getLogger(__name__)
# 单个影子记录旁路文件的读取上限字节数（200 轮日志远低于此值，超限按无记录处理）。
SHADOW_RECORD_MAX_BYTES = 2 * 1024 * 1024
# 新轮次使用账一直是 pending 时最多等待的秒数，超过后该轮记为跳过、续点前移。
SHADOW_USAGE_WAIT_SECONDS = 7200
# 取轮续点回退的秒数：终态行可能晚于结束时间才进入使用账（与 S3 续点余量一致），回退窗口内的轮次靠已处理编号去重。
SHADOW_CURSOR_MARGIN_SECONDS = 600
# 影子执行守护池：工作项有持久租约与 attempt 围栏，进程退出后由租约过期回收，过期工位不能提交。
_EXECUTOR = DurableDaemonThreadPoolExecutor(max_workers=2, thread_name_prefix='monitor-shadow')
_READY_COVERAGE = frozenset({'complete', 'no_calls', 'target'})
_SHELL_TOOLS = frozenset({'run_command', 'terminal_session'})


# LLM: 测试可传入时间做时光旅行；生产缺省取当前时间。
# 函数用途: 统一取当前时间戳。
def _now(now) -> float:
    return time.time() if now is None else float(now)


# LLM: 本机时区分钟精度，0 或缺失给空串；只用于展示。
# 函数用途: 把时间戳格式化成视图时间。
def fmt_time(value) -> str:
    from datetime import datetime

    try:
        return datetime.fromtimestamp(float(value)).astimezone().strftime('%Y-%m-%d %H:%M') if value else ''
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


# LLM: job_id 只接受原仓库生成的 job_ 前缀安全 ID，旁路文件名与 job_id 一一对应。
# 函数用途: 返回影子记录相对调度根的路径片段。
def _record_parts(job_id) -> tuple[str, str]:
    from ..assets import safe_asset_id

    identifier = safe_asset_id(job_id)
    if not identifier.startswith('job_'):
        raise ValueError('监控编号必须以 job_ 开头')
    return SHADOW_DIR_NAME, identifier + '.json'


# LLM: nofollow 有界读；缺失、损坏、超限、job 或 owner 不符都按"没有影子记录"返回 None，读路径不取锁。
# 函数用途: 读取一个监控的影子记录。
def read_shadow_record(root, job_id, *, owner=None, prefix: tuple[str, ...] = ()) -> dict | None:
    from ..common.nofollow_fs import ManagedFileReadLimitExceeded, read_bytes_beneath

    try:
        raw = read_bytes_beneath(Path(root), (*prefix, *_record_parts(job_id)), max_bytes=SHADOW_RECORD_MAX_BYTES)
    except (OSError, ValueError, ManagedFileReadLimitExceeded):
        return None
    return parse_record(raw, str(job_id), owner)


# LLM: 只列一次目录，目录缺失或不可读按"没有影子"处理；原子写的临时文件不以 job_ 开头，自然排除。
# 函数用途: 列出调度根下有影子记录的监控编号。
def shadow_job_ids(root) -> list[str]:
    from ..common.nofollow_fs import list_names_beneath

    try:
        names = list_names_beneath(Path(root), (SHADOW_DIR_NAME,))
    except (OSError, ValueError):
        return []
    return sorted(name[:-5] for name in names if name.startswith('job_') and name.endswith('.json'))


# LLM: 唯一写入口：在原调度账本写锁内重读记录交给 mutate（mutate 自己做 CAS 判断，返回 None 表示不写）；revision 加一、
#   配额准入后原子替换。不建锁文件、不改 store.json；mutate 抛出的异常原样上抛，什么都不写。
# 函数用途: 读改写一个监控的影子记录，返回写后（或未写时的当前）记录。
def _update_record(repository, job_id: str, mutate, *, now: float) -> dict | None:
    from ..common.nofollow_fs import write_text_atomic_beneath
    from ..user_space.owner_quota import OwnerQuotaChange

    with repository._owned_store_write() as admission:
        current = read_shadow_record(repository.root, job_id, owner=repository.owner)
        updated = mutate(deepcopy(current) if current is not None else None)
        if updated is None or updated == current:
            return current
        updated['revision'] = (current['revision'] if current is not None else 0) + 1
        updated['updated_at'] = now
        text = json.dumps(updated, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str) + '\n'
        parts = _record_parts(job_id)
        admission.check([OwnerQuotaChange(repository.root.joinpath(*parts), len(text.encode('utf-8')))])
        write_text_atomic_beneath(repository.root, parts, text)
    _note_candidate_rewire(repository, current, updated, now=now)
    return updated


# LLM: 状态或已比对轮数变化时，在账本写锁之外把进度回写到来源监控的工作流候选（S5 rewire）；两边不嵌套持锁，
#   S5 侧没有对应候选时只做一次只读查询；尽力而为，失败不影响影子本身。账本不在 owner 的 data/scheduler 下时不回写。
# 函数用途: 同步影子进度到固化候选。
def _note_candidate_rewire(repository, before, after: dict, *, now: float) -> None:
    counters = after.get('counters') or {}
    if before is not None and before.get('status') == after.get('status') \
            and (before.get('counters') or {}).get('compared') == counters.get('compared'):
        return
    root = Path(repository.root)
    if root.parts[-2:] != ('data', 'scheduler'):
        return
    from ..assets.asset_candidates import set_candidate_rewire

    set_candidate_rewire(root.parent.parent, job_id=after.get('job_id'),
                         workflow_id=(after.get('candidate') or {}).get('id'), status=after.get('status'),
                         compared=counters.get('compared') or 0, matched=counters.get('matched') or 0, now=now)


# LLM: 阈值走参数中心（/settings 可调）；缺失或非法值回到规范默认。
# 函数用途: 读取影子切换阈值的设置参数 (min_rounds, min_hours)。
def switch_defaults(agent) -> tuple[int, float]:
    from ..settings.defaults import config_value_or_default, default_config_int

    config = getattr(agent, 'config', None)
    rounds = config_value_or_default(config, 'scheduler_shadow_min_rounds')
    if isinstance(rounds, bool) or type(rounds) is not int or rounds < 1:
        rounds = default_config_int('scheduler_shadow_min_rounds', minimum=1)
    hours = config_value_or_default(config, 'scheduler_shadow_min_hours')
    if isinstance(hours, bool) or type(hours) not in (int, float) or hours < 0:
        hours = default_config_int('scheduler_shadow_min_hours', minimum=0)
    return rounds, float(hours)


# LLM: 通过原执行目标解析链（工具运行时 + 固定版本）核对候选版本确实已发布，返回可直接写入 execution_target 的规范目标与定义。
# 函数用途: 解析影子候选的执行目标与工作流定义。
def _resolve_candidate(agent, candidate: dict) -> tuple[dict, dict]:
    from .execution_policy import normalize_execution_target, resolve_execution_target
    from .schedule import ScheduleValidationError

    try:
        target, definition = resolve_execution_target(agent, {
            'kind': 'workflow', 'asset_id': candidate['id'], 'pinned_version': candidate['version'],
            'input_ref': {'inputs': deepcopy(candidate['inputs'])}}, historical=True)
        target = normalize_execution_target({key: target[key] for key in (
            'kind', 'asset_id', 'execution_definition_ref', 'input_ref', 'pinned_version') if key in target})
    except ScheduleValidationError as exc:
        raise ShadowInputError('SCHEDULER_SHADOW_INVALID', f'候选工作流版本不可用：{exc}') from exc
    if definition is None:
        raise ShadowInputError('SCHEDULER_SHADOW_INVALID', '候选工作流版本不存在，请先 publish')
    return target, _normalized_definition(definition)


# LLM: 与引擎 _definition 同一规范化（补步骤引用），只读。
# 函数用途: 把工作流定义对象规范成引擎使用的 dict。
def _normalized_definition(definition) -> dict:
    from ..assets.workflow_store import WorkflowDefinition, with_workflow_step_refs
    from ..workflows.models import payload

    value = definition.to_dict() if hasattr(definition, 'to_dict') else definition
    return with_workflow_step_refs(WorkflowDefinition.from_any(payload(value))).to_dict()


# LLM: 从记录里冻结的规范目标重新取历史版本定义（不需要 Agent）；版本被删或缺 blob 时抛原执行目标错误。
# 函数用途: 加载影子候选的固定版本定义。
def _candidate_definition(owner_home, target: dict) -> dict:
    from .pinned_targets import resolve_pinned_target

    _resolved, historical = resolve_pinned_target(Path(owner_home), deepcopy(target), None, None)
    return _normalized_definition(historical)


# LLM: run 策略要求平台执行沙箱：Linux 用 bubblewrap，macOS 用 sandbox-exec；都没有时明确拒绝，不降级为无沙箱运行。
# 函数用途: 校验当前平台可以安全执行 run 策略。
def _require_run_sandbox() -> None:
    import shutil
    import sys

    if sys.platform.startswith('linux'):
        from ..tooling.sandbox import find_bwrap

        available = find_bwrap() is not None
    elif sys.platform == 'darwin':
        available = bool(shutil.which('sandbox-exec')) or Path('/usr/bin/sandbox-exec').is_file()
    else:
        available = False
    if not available:
        raise ShadowInputError('SCHEDULER_SHADOW_SANDBOX_UNAVAILABLE',
                               '当前平台没有可用的执行沙箱（Linux 需要 bubblewrap，macOS 需要 sandbox-exec），'
                               '不能使用 run 策略；请改用 replay 或 block')


# LLM: 工具 shadow_start：先完整校验（候选必须是已发布工作流版本、描述按 W0 校验、策略与一致性规格互不冲突），
#   再在原账本写锁内写入新记录；同一监控已有进行中的影子或仍在回退保留期的切换时拒绝。只登记，不改监控本身。
# 函数用途: 为一个监控开始影子运行，返回状态视图。
def shadow_start(agent, repository, job_id: str, params: dict, *, now=None) -> dict:
    from ..assets.asset_description import description_view
    from .monitor_state import monitor_logic_version, read_description_block

    current = _now(now)
    job = repository.get_job(job_id)
    if len(job.get('rules') or ()) > 1:
        raise ShadowInputError('SCHEDULER_SHADOW_UNSUPPORTED',
                               '多规则监控（两条及以上规则）暂不支持影子切换；单任务监控（含只有一条规则的监控）可以')
    switch_policy = normalize_switch_policy(params.get('switch_policy'))
    raw_candidate = params.get('candidate')
    candidate = normalize_candidate(raw_candidate if raw_candidate is not None
                                    else monitor_workflow_candidate(agent.home_paths, job_id))
    target, definition = _resolve_candidate(agent, candidate)
    steps = {spec['step_id']: (str(spec.get('mode') or ''), str(spec.get('script_id') or '')) for spec in definition['steps']}
    # 只给 job_id 与候选也能开始：一致性规格、逐步策略、切换后描述缺省由候选工作流与监控推出（见 shadow_policy 缺省）。
    explicit = params.get('description_after_switch')
    description = normalize_description_after_switch(explicit if explicit is not None else _default_description(job, target))
    parity = normalize_parity(params['parity'] if params.get('parity') is not None else default_parity(steps))
    policies = normalize_step_policies(
        params['step_policies'] if params.get('step_policies') is not None else default_step_policies(steps), steps)
    check_effect_policies(parity, policies, steps)
    if any(item['policy'] == 'run' or item['fallback'] == 'run' for item in policies.values()):
        _require_run_sandbox()
    spec = {'candidate': {**candidate, 'execution_target': target}, 'description_after_switch': description,
            'parity': parity, 'step_policies': policies, 'switch_policy': switch_policy}
    logic_version = monitor_logic_version(job)
    revision = description_view(read_description_block(repository.root, job_id, owner=repository.owner))['revision']

    # LLM: 锁内复核：进行中或回退保留期内的已切换记录不能被覆盖。
    # 函数用途: 生成新的影子记录。
    def mutate(existing):
        if existing is not None and existing['status'] in ACTIVE_STATUSES:
            raise ShadowInputError('SCHEDULER_SHADOW_EXISTS', '该监控已有进行中的影子运行；先 shadow_stop 再重新开始')
        archive = (existing or {}).get('archive') or {}
        if existing is not None and existing['status'] == 'switched' and float(archive.get('expires_at') or 0) > current:
            raise ShadowInputError('SCHEDULER_SHADOW_EXISTS', '该监控上次影子切换仍在回退保留期；需要时先 shadow_rollback')
        return new_record(job_id, repository.owner, spec, logic_version=logic_version, description_revision=revision,
                          now=current)

    record = _update_record(repository, job_id, mutate, now=current)
    return _view(agent, record, now=current)


# LLM: 没给 candidate 时用该监控自动生成的工作流：已有正式版本就用最新版本（不替别人发布正在改的草稿）；只有草稿时用候选里
#   登记的描述走 workflows publish 原路径发布一次（完整校验、R2 描述、版本记录），再用发布出的版本号。都没有时返回可修正的错误。
# 函数用途: 解析（必要时发布）监控自动生成的工作流，返回影子候选 {kind, id, version}。
def monitor_workflow_candidate(home, job_id: str) -> dict:
    from ..assets.asset_candidates import monitor_workflow
    from ..assets.revision_history import get_draft, latest_version
    from ..tooling.workflows_tool import WorkflowsTool

    owner_home = Path(home.owner_home_dir)
    found = monitor_workflow(owner_home, job_id)
    if found is None:
        raise ShadowInputError('SCHEDULER_SHADOW_INVALID',
                               '该监控还没有自动生成的工作流（重复的脚本步骤还不够，或脚本还没全部固化）；'
                               '先用 scripts/workflows 建好工作流并 publish，再带 candidate{kind:workflow,id,version} 重试')
    workflow_id = found['id']
    latest = latest_version(owner_home, 'workflow', workflow_id)
    if latest is None:
        if get_draft(owner_home, 'workflow', workflow_id) is None:
            raise ShadowInputError('SCHEDULER_SHADOW_INVALID',
                                   f'该监控自动生成的工作流 {workflow_id} 既没有发布过、草稿也已不在（草稿 14 天未发布会被清理）；'
                                   '先用 workflows 重新建好并 publish，再带 candidate 重试')
        outcome = WorkflowsTool(owner_home, owner_id=getattr(home, 'owner_id', '')).execute({
            'action': 'publish', 'workflow_id': workflow_id,
            'description': found['description'] or f'由监控 {job_id} 重复的固定脚本步骤自动生成的工作流。',
            'summary_line': f'自动发布：监控 {job_id} 的影子候选'})
        latest = latest_version(owner_home, 'workflow', workflow_id) if outcome.ok else None
        if latest is None:
            raise ShadowInputError('SCHEDULER_SHADOW_INVALID',
                                   f'该监控自动生成的工作流 {workflow_id} 发布失败（{outcome.error_code or "未记录版本"}）；'
                                   '用 workflows complete_draft 补全草稿并 publish，再带 candidate 重试')
    return {'kind': 'workflow', 'id': workflow_id, 'version': latest['version']}


# LLM: 没给 description_after_switch 时用 W1 确定性描述（与回退缺旧描述时同一生成器），按切换后的执行目标描述监控。
# LLM: 没给 description_after_switch 时用 W1 确定性描述（与回退缺旧描述时同一生成器），按切换后的执行目标描述监控。
# 函数用途: 生成影子切换后的缺省监控描述。
def _default_description(job: dict, target: dict) -> str:
    from ..assets.description_generator import deterministic_description

    return deterministic_description('monitor', {
        'name': job.get('name', ''), 'alias': job.get('alias', ''),
        'execution_target': {'kind': target.get('kind'), 'id': target.get('asset_id'), 'version': target.get('pinned_version')}})


# LLM: 单任务监控有两种存法：旧单任务（没有 rules，执行目标在监控顶层）与只有一条规则的监控（执行目标在这条规则里；
#   提示词执行是 use_llm=true，工作流执行要求 use_llm=false 且不带 tool）。只有一条规则时整条规则定义（去掉运行字段）
#   带回原 update_job，只改 execution_target/use_llm/tool 三项；规则编号、计划与启用不变，下一次运行时间和运行计数原样保留。
# 函数用途: 生成把执行方式写成 action（含 execution_target，规则监控另含 use_llm/tool）的监控补丁。
def _target_patch(job: dict, action: dict) -> dict:
    from .monitor_state import _RUNTIME_FIELDS

    rules = job.get('rules')
    if not rules:
        return {'execution_target': deepcopy(action.get('execution_target'))}
    rule = {key: deepcopy(value) for key, value in rules[0].items() if key not in _RUNTIME_FIELDS}
    rule.update({key: deepcopy(action.get(key)) for key in ('execution_target', 'use_llm', 'tool')})
    return {'rules': [rule]}


# LLM: 与 _target_patch 同一口径：只有一条规则时读这条规则的执行目标，旧单任务读监控顶层。
# 函数用途: 取单任务监控当前的执行目标（没有时返回空字典）。
def _current_target(job: dict) -> dict:
    holder = (job.get('rules') or [job])[0]
    target = holder.get('execution_target')
    return target if isinstance(target, dict) else {}


# LLM: 记录里显式给出的阈值优先，否则用当前设置参数。
# 函数用途: 取一条影子记录的有效切换阈值 (min_rounds, min_hours)。
def _thresholds(agent, record: dict) -> tuple[int, float]:
    default_rounds, default_hours = switch_defaults(agent)
    return effective_switch_policy(record, default_rounds=default_rounds, default_hours=default_hours)


# LLM: 视图阈值按记录显式值或当前设置参数计算。
# 函数用途: 生成工具返回的影子状态视图。
def _view(agent, record: dict, *, now: float) -> dict:
    rounds, hours = _thresholds(agent, record)
    return status_view(record, now=now, min_rounds=rounds, min_hours=hours, fmt=fmt_time)


# LLM: 只读、不取锁。
# 函数用途: 工具 shadow_status：返回一个监控的影子状态视图。
def shadow_status(agent, repository, job_id: str, *, now=None) -> dict:
    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if record is None:
        raise ShadowInputError('SCHEDULER_SHADOW_NOT_FOUND', '该监控没有影子运行记录')
    return _view(agent, record, now=_now(now))


# LLM: 只把进行中的影子置为 stopped 并清掉执行占位与比较队列；正在运行的影子工位提交时会因围栏失效被拒，不改监控本身。
# 函数用途: 工具 shadow_stop：停止一个监控的影子运行。
def shadow_stop(agent, repository, job_id: str, *, now=None) -> dict:
    current = _now(now)

    # LLM: 锁内复核状态。
    # 函数用途: 生成停止后的影子记录。
    def mutate(existing):
        if existing is None:
            raise ShadowInputError('SCHEDULER_SHADOW_NOT_FOUND', '该监控没有影子运行记录')
        if existing['status'] not in ACTIVE_STATUSES:
            raise ShadowInputError('SCHEDULER_SHADOW_NOT_ACTIVE', f"影子运行当前是 {existing['status']}，不需要停止")
        existing.update(status='stopped', reason='按要求停止', active=None, compare_queue=[], switch_pending=None)
        return existing

    return _view(agent, _update_record(repository, job_id, mutate, now=current), now=current)


# LLM: 只在切换写入后监控没有被再改过（逻辑版本仍等于切换后的版本）且归档未过期时回退：执行目标恢复为归档值，描述恢复为
#   切换前正文（没有旧描述时用 W1 确定性描述），历史摘要"回退到切换前"。CAS 冲突时重读一次，逻辑版本没变才重试。
# 函数用途: 工具 shadow_rollback：一步回退影子自动切换。
def shadow_rollback(agent, repository, job_id: str, *, now=None) -> dict:
    from .monitor_state import MonitorAssetChange, monitor_logic_version

    current = _now(now)
    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if record is None:
        raise ShadowInputError('SCHEDULER_SHADOW_NOT_FOUND', '该监控没有影子运行记录')
    archive, switch = record.get('archive') or {}, record.get('switch') or {}
    if record['status'] != 'switched' or not archive or not switch:
        raise ShadowInputError('SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE', f"影子运行当前是 {record['status']}，没有可回退的切换")
    if float(archive.get('expires_at') or 0) <= current:
        raise ShadowInputError('SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE', '切换前定义的归档已过保留期，不能一步回退')
    job = repository.get_job(job_id)
    expected_logic = switch.get('logic_version_after')
    if monitor_logic_version(job) != expected_logic:
        raise ShadowInputError('SCHEDULER_SHADOW_ROLLBACK_REFUSED',
                               '切换后监控已被修改过，不能直接回退到切换前；请先确认当前逻辑，再用 update 显式修改')
    change = MonitorAssetChange(description=_archived_description(archive, job), require_description=True, by_kind='agent',
                                change_summary='回退到切换前')
    archived = archive.get('job') or {}
    patch = _target_patch(job, (archived.get('rules') or [archived])[0])
    updated = _update_job_fresh(repository, job_id, patch, change, job, expected_logic)
    if updated is None:
        raise ShadowInputError('SCHEDULER_SHADOW_ROLLBACK_REFUSED', '回退时监控刚被修改，已放弃回退；请重新查看后再决定')

    # LLM: 锁内只在仍是同一次切换时记回退。
    # 函数用途: 生成回退后的影子记录。
    def mutate(existing):
        if existing is None or existing['status'] != 'switched':
            return None
        existing.update(status='rolled_back', reason='已回退到切换前')
        existing['rollback'] = {'at': current, 'logic_version_after': monitor_logic_version(updated),
                                'version_after': int(updated['version'])}
        return existing

    return {**_view(agent, _update_record(repository, job_id, mutate, now=current), now=current),
            'job_version': int(updated['version']), 'logic_version': monitor_logic_version(updated)}


# LLM: 归档里有切换前描述就原样恢复；监控原本没有描述时由 W1 确定性描述按归档定义生成（不调模型）。
# 函数用途: 取回退时要写回的描述正文。
def _archived_description(archive: dict, job: dict) -> str:
    text = str((archive.get('description') or {}).get('text') or '').strip()
    if text:
        return text
    from ..assets.description_generator import deterministic_description

    definition = archive.get('job') or {}
    # 只有一条规则的监控，提示词与执行目标在这条规则里。
    definition = (definition.get('rules') or [definition])[0]
    return deterministic_description('monitor', {'name': job.get('name', ''), 'prompt': definition.get('prompt', ''),
                                                 'execution_target': definition.get('execution_target')})


# LLM: 记录版本每轮运行都会上涨，所以写入前现读一次并用新读到的版本做 CAS；冲突时重读一次，逻辑版本没变才重试，
#   变了返回 None（视为"被修改"）。
# 函数用途: 用最新记录版本经原 update_job 写入监控逻辑与描述。
def _update_job_fresh(repository, job_id, patch, change, job, expected_logic):
    from .monitor_state import monitor_logic_version
    from .repository import SchedulerConflictError

    for attempt in (1, 2):
        try:
            return repository.update_job(job_id, patch=deepcopy(patch), expected_version=int(job['version']),
                                         asset_change=change)
        except SchedulerConflictError:
            job = repository.get_job(job_id)
            if attempt == 2 or monitor_logic_version(job) != expected_logic:
                return None
    return None


# LLM: Gateway owner 维护拍（local/main 每拍、飞书 scoped owner 每次访问）与独立 CLI 维护入口在使用账刷新之后调用；
#   没有影子记录时只列一次目录；有影子但都没有待办（无新结束轮次、无执行中/待比较/待切换、无到期通知）时只读各自的小记录与
#   一次使用账查询，不读调度账本。任何故障只返回结构化结果、不抛异常；模型调用全部交守护工位，不占维护通道。
# 函数用途: 推进一个 owner 的全部监控影子运行（取轮、比较、切换、通知）。
def refresh_owner_monitor_shadows(agent, home, *, now=None, submit=None) -> dict:
    try:
        root = Path(home.owner_home_dir) / 'data' / 'scheduler'
        job_ids = shadow_job_ids(root)
        if not job_ids:
            return {'executed': False, 'reason': 'no_shadows'}
        current = _now(now)
        busy = [job_id for job_id in job_ids if _needs_pass(agent, home, root, job_id, now=current)]
        if not busy:
            return {'executed': False, 'reason': 'quiet', 'checked': len(job_ids)}
        from .monitor_state import _resolve_repository

        repository = _resolve_repository(Path(home.owner_home_dir))
        results = {}
        for job_id in busy:
            try:
                results[job_id] = _advance_shadow(agent, repository, home, job_id, now=current, submit=submit)
            except Exception as exc:  # noqa: BLE001 - 一个监控的影子故障不能挡住其它监控与所在维护拍。
                _LOGGER.warning('MONITOR_SHADOW_ADVANCE_FAILED job_id=%s error_type=%s', job_id, type(exc).__name__)
                results[job_id] = 'error:' + type(exc).__name__
        return {'executed': True, 'shadows': results}
    except Exception as exc:  # noqa: BLE001 - 派生的影子推进故障不能拖垮 owner 维护。
        _LOGGER.warning('MONITOR_SHADOW_PASS_FAILED error_type=%s', type(exc).__name__)
        return {'executed': False, 'reason': 'shadow_unavailable', 'error_type': type(exc).__name__}


# LLM: 无锁只读预检：活动记录有执行占位、待比较、待切换、到期的切换或差异通知，或使用账里有未处理的新结束轮次时才需要推进。
#   监控被改或被删在下一次有新轮次时识别（跨越修改的那一轮本来就不比较）。读不到按不需要处理。
# 函数用途: 判断一个监控的影子本拍是否需要推进。
def _needs_pass(agent, home, root: Path, job_id: str, *, now: float) -> bool:
    record = read_shadow_record(root, job_id)
    if record is None or record['status'] not in ACTIVE_STATUSES:
        return False
    if record.get('switch_pending') or record.get('active') or record['compare_queue'] or divergence_notice_due(record, now=now):
        return True
    rounds, hours = _thresholds(agent, record)
    if switch_due(record, now=now, min_rounds=rounds, min_hours=hours):
        return True
    cursor = record['cursor']
    seen = set(cursor.get('seen_run_ids') or [])
    rows = _finished_rounds(Path(home.owner_home_dir), job_id, since=float(cursor.get('ended_at') or 0.0))
    return any(row['run_id'] not in seen for row in rows)


# LLM: 单个监控一拍：未完成的切换先收尾；逻辑版本变了就按新定义重新计数；取新轮次（只读使用账）、过期租约记跳过、
#   至多认领一轮交守护工位；再比较已执行轮次、按需发差异通知、达标则切换。锁内只做记录读改写。
# 函数用途: 推进一个监控的影子运行，返回本拍动作摘要。
def _advance_shadow(agent, repository, home, job_id: str, *, now: float, submit) -> str:
    from .monitor_state import monitor_logic_version
    from .repository import SchedulerNotFoundError

    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if record is None or record['status'] not in ACTIVE_STATUSES:
        return 'idle' if record is None else record['status']
    try:
        job = repository.get_job(job_id)
    except SchedulerNotFoundError:
        _update_record(repository, job_id, lambda rec: {
            **rec, 'status': 'stopped', 'reason': '监控已删除', 'active': None, 'compare_queue': []}
            if rec is not None and rec['status'] in ACTIVE_STATUSES else None, now=now)
        return 'stopped'
    if len(job.get('rules') or ()) > 1:
        # 影子期间加了规则：候选只代替原来那一条任务，不能代表多规则监控，停止而不是切换。
        _update_record(repository, job_id, lambda rec: {
            **rec, 'status': 'stopped', 'reason': '监控已改成多规则，影子切换不支持多规则', 'active': None, 'compare_queue': []}
            if rec is not None and rec['status'] in ACTIVE_STATUSES else None, now=now)
        return 'stopped'
    if record.get('switch_pending'):
        return _finish_pending_switch(agent, repository, job_id, job, record, now=now)
    logic_version = monitor_logic_version(job)
    if logic_version != record['baseline']['logic_version']:
        record = _restart_after_edit(repository, job_id, logic_version, now=now) or record
    claim = _take_rounds(repository, home, job_id, record, now=now)
    if claim is not None:
        handler = _analysis_handler(agent)
        task = partial(_worker_entry, agent, handler, home, job_id, claim, now=None if submit is None else now)
        (submit or _EXECUTOR.submit)(task)
    _compare_queue(repository, home, job_id, now=now)
    record = read_shadow_record(repository.root, job_id, owner=repository.owner) or record
    _maybe_notify_divergence(repository, job, record, now=now)
    rounds, hours = _thresholds(agent, record)
    if switch_due(record, now=now, min_rounds=rounds, min_hours=hours):
        return _perform_switch(agent, repository, job_id, record, now=now)
    return 'launched' if claim is not None else record['status']


# LLM: 读当前描述版本后按新定义重新计数；只在记录仍是活动状态时写。
# 函数用途: 把"监控在影子期间被修改"写进影子记录。
def _restart_after_edit(repository, job_id: str, logic_version: int, *, now: float) -> dict | None:
    from ..assets.asset_description import description_view
    from .monitor_state import read_description_block

    revision = description_view(read_description_block(repository.root, job_id, owner=repository.owner))['revision']
    return _update_record(repository, job_id, lambda rec: rec if rec is None or rec['status'] not in ACTIVE_STATUSES else
                          restart_for_edit(rec, logic_version=logic_version, description_revision=revision, now=now),
                          now=now)


# LLM: 只读使用账（mode=ro，S3 维护拍写入，不碰调度历史锁）：按结束时间续点取本监控终态轮次。
# 函数用途: 列出续点之后结束的生产轮次。
def _finished_rounds(owner_home, job_id: str, *, since: float, limit: int = 64) -> list[dict]:
    from ..assets.asset_usage import _reader

    with _reader(owner_home) as conn:
        if conn is None:
            return []
        rows = conn.execute('SELECT run_id,rule_id,status,started_at,ended_at,coverage FROM usage_rounds '
                            'WHERE job_id=? AND ended_at>=? ORDER BY ended_at LIMIT ?', (job_id, since, limit)).fetchall()
    keys = ('run_id', 'rule_id', 'status', 'started_at', 'ended_at', 'coverage')
    return [dict(zip(keys, row)) for row in rows]


# LLM: 锁外只读新轮次（pending 轮次等使用账刷新补抽，不在维护通道里抽取）；锁内复核续点与执行占位后：
#   过期租约的执行记跳过；影子仍在跑时新轮次记跳过（不比较不计数）；否则认领第一轮生产成功且使用账就绪的轮次，其余记跳过。
#   生产未成功的轮次不比较；使用账超过 2 小时仍 pending 的轮次记跳过以免续点停住。返回认领信息或 None。
# 函数用途: 取新结束的生产轮次并至多认领一轮影子执行。
def _take_rounds(repository, home, job_id: str, record: dict, *, now: float) -> dict | None:
    owner_home = Path(home.owner_home_dir)
    rows = _finished_rounds(owner_home, job_id, since=float(record['cursor'].get('ended_at') or 0.0))
    seen = set(record['cursor'].get('seen_run_ids') or [])
    # pending 轮次不在维护通道里按需抽取（S3 每批要读一遍全部登记脚本正文）：使用账刷新会补抽，就绪后再认领。
    fresh = [row for row in rows if row['run_id'] not in seen]
    lease_expired = bool(record.get('active')) and float(record['active'].get('lease_until') or 0) < now
    if not fresh and not lease_expired:
        return None
    claimed: dict = {}

    # LLM: 锁内复核：记录不再活动或续点已被别的进程推进时按最新记录重算，认领与跳过都只写一次。
    # 函数用途: 把新轮次的跳过/认领写进影子记录。
    def mutate(rec):
        if rec is None or rec['status'] not in ACTIVE_STATUSES:
            return None
        entries, seen_ids = [], list(rec['cursor'].get('seen_run_ids') or [])
        since = float(rec['baseline'].get('since') or 0.0)
        active = rec.get('active')
        if active and float(active.get('lease_until') or 0) < now:
            entries.append(_skip_entry(active, 'shadow_lost', now))
            active = None
        stuck = None
        for row in fresh:
            if row['run_id'] in seen_ids:
                continue
            if row['status'] == 'done' and row['coverage'] in ('pending', 'not_finished'):
                if now - float(row['ended_at']) < SHADOW_USAGE_WAIT_SECONDS:
                    stuck = row['ended_at'] if stuck is None else min(stuck, row['ended_at'])
                    continue
            seen_ids.append(row['run_id'])
            if float(row['started_at']) < since:
                continue
            if row['status'] != 'done':
                entries.append(_skip_entry(row, f"production_{row['status']}", now))
            elif row['coverage'] not in _READY_COVERAGE:
                entries.append(_skip_entry(row, f"usage_{row['coverage']}", now))
            elif active or claimed:
                entries.append(_skip_entry(row, 'shadow_busy', now))
            else:
                claimed.update(run_id=row['run_id'], started_at=float(row['started_at']), ended_at=float(row['ended_at']),
                               attempt_id=uuid.uuid4().hex, claimed_at=now, lease_until=now + SHADOW_RUN_LEASE_SECONDS,
                               baseline_logic_version=rec['baseline']['logic_version'])
        for entry in entries:
            rec = apply_round_outcome(rec, entry)
        processed = [float(row['ended_at']) - SHADOW_CURSOR_MARGIN_SECONDS for row in fresh if row['run_id'] in seen_ids]
        cursor = max([float(rec['cursor'].get('ended_at') or 0.0), *processed])
        rec['cursor'] = {'ended_at': min(cursor, stuck) if stuck is not None else cursor,
                         'seen_run_ids': seen_ids[-SHADOW_SEEN_RUN_IDS_ENTRIES:]}
        rec['active'] = dict(claimed) if claimed else active
        return rec

    _update_record(repository, job_id, mutate, now=now)
    current = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if claimed and current is not None and (current.get('active') or {}).get('attempt_id') == claimed.get('attempt_id'):
        return dict(claimed)
    return None


# LLM: 生产调用正文在预算内读不到（偏移页未覆盖、没有可用扫描标记且整读超时）时抛出：本轮记跳过，不当作差异。
# 类用途: 标记本轮生产正文暂不可读。
class _ProductionUnavailable(Exception):
    pass


# LLM: 跳过条目只记编号、时间与原因，不比较不计数。
# 函数用途: 生成一条跳过的轮次日志。
def _skip_entry(row: dict, reason: str, now: float) -> dict:
    return {'run_id': row.get('run_id', ''), 'started_at': float(row.get('started_at') or 0.0),
            'ended_at': float(row.get('ended_at') or 0.0), 'compared_at': now, 'outcome': 'skipped', 'reason': reason,
            'diff': '', 'flags': []}


# LLM: 维护拍里只取工作流工具已装配的分析回调（同一 Agent 的模型后端；本身禁止调用工具），取不到时返回 None。
# 函数用途: 取得影子里执行模型分析节点的回调。
def _analysis_handler(agent):
    try:
        runtime = agent.tools.runtime_snapshot(allowed_tools=['workflows']).runtime('workflows')
        handler = getattr(runtime.handler, 'analysis_handler', None) if runtime is not None else None
    except Exception:  # noqa: BLE001 - 没有工作流工具时分析节点按分析器不可用失败。
        handler = None
    return handler if callable(handler) else None


# LLM: 守护工位入口：在空的上下文里执行（不继承维护拍的截止时间等上下文变量）；中断/取消不提交，留给租约过期回收；
#   其它故障只记日志（执行池的 Future 没人取结果），该轮由租约过期记为跳过。
# 函数用途: 在守护工位里执行一轮影子并提交结果。
def _worker_entry(agent, handler, home, job_id: str, claim: dict, *, now=None) -> None:
    try:
        Context().run(_shadow_worker, agent, handler, home, job_id, claim, now)
    except Exception as exc:  # noqa: BLE001 - 后台工位不能把异常留给无人读取的 Future。
        _LOGGER.warning('MONITOR_SHADOW_WORKER_FAILED job_id=%s error_type=%s', job_id, type(exc).__name__)


# LLM: 先核对认领仍有效再执行；执行完在锁内复核 attempt 围栏后清掉占位、把结果放进比较队列，随即尝试比较。
# 函数用途: 执行一轮影子并提交到比较队列。
def _shadow_worker(agent, handler, home, job_id: str, claim: dict, now) -> None:
    from ..common.cancellation import ToolCancelled
    from .monitor_state import _resolve_repository

    owner_home = Path(home.owner_home_dir)
    repository = _resolve_repository(owner_home)
    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if not _claim_current(record, claim):
        return
    try:
        result = execute_shadow_round(agent, handler, owner_home, record, claim)
    except (InterruptedError, ToolCancelled):
        return
    except _ProductionUnavailable:
        result = {'status': 'unavailable', 'error': 'SHADOW_PRODUCTION_UNAVAILABLE', 'steps': {}, 'invocations': [],
                  'intended': [], 'fact_values': {}, 'flags': []}
    except Exception as exc:  # noqa: BLE001 - 影子执行故障记为本轮影子失败（参与比较），不影响生产。
        _LOGGER.warning('MONITOR_SHADOW_EXECUTION_FAILED job_id=%s error_type=%s', job_id, type(exc).__name__)
        result = {'status': 'failed', 'error': f'SHADOW_EXECUTION_ERROR: {type(exc).__name__}', 'steps': {},
                  'invocations': [], 'intended': [], 'fact_values': {}, 'flags': []}
    current = _now(now)
    entry = {key: claim[key] for key in ('run_id', 'started_at', 'ended_at', 'baseline_logic_version')}
    entry.update(executed_at=current, shadow=result)

    # LLM: attempt 围栏：只有仍持有同一认领才能提交。
    # 函数用途: 把影子结果放进比较队列。
    def mutate(rec):
        if not _claim_current(rec, claim):
            return None
        rec['active'] = None
        rec['compare_queue'] = [*rec['compare_queue'], entry][-SHADOW_COMPARE_QUEUE_ENTRIES:]
        return rec

    _update_record(repository, job_id, mutate, now=current)
    _compare_queue(repository, home, job_id, now=current)


# LLM: 认领有效 = 记录仍活动且执行占位的 attempt 与本次一致。
# 函数用途: 判断一次影子认领是否仍然有效。
def _claim_current(record, claim: dict) -> bool:
    return (isinstance(record, dict) and record.get('status') in ACTIVE_STATUSES
            and (record.get('active') or {}).get('attempt_id') == claim.get('attempt_id'))


# LLM: 只读：已执行轮次逐条取覆盖度（pending 时按需抽取一次），就绪的用 round_invocations 比较，超过 31 天仍 pending 的记跳过；
#   锁内只合入仍在队列里且基线未变的条目，计数统一由 apply_round_outcome 推进。
# 函数用途: 比较已执行的影子轮次与生产调用。
def _compare_queue(repository, home, job_id: str, *, now: float) -> None:
    from ..assets.asset_usage import round_invocations
    from ..assets.usage_store import extract_rounds_now

    owner_home = Path(home.owner_home_dir)
    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if record is None or record['status'] not in ACTIVE_STATUSES or not record['compare_queue']:
        return
    decided = {}
    # 一批只抽一次（S3 每批要读一遍登记脚本正文），已完整的轮次只是一次覆盖度查询。
    coverages = extract_rounds_now(owner_home, [entry['run_id'] for entry in record['compare_queue']], budget_seconds=1.0)
    for entry in record['compare_queue']:
        coverage = coverages.get(entry['run_id'], 'pending')
        if (entry['shadow'] or {}).get('status') == 'unavailable':
            decided[entry['run_id']] = _skip_entry(entry, 'production_unavailable', now)
        elif coverage in _READY_COVERAGE:
            production = round_invocations(owner_home, entry['run_id'])
            try:
                outcome = compare_round(record['parity'], production, entry['shadow'],
                                        body_of=_body_lookup(owner_home, entry, production))
            except _ProductionUnavailable:
                decided[entry['run_id']] = _skip_entry(entry, 'production_unavailable', now)
                continue
            shadow = entry['shadow'] or {}
            decided[entry['run_id']] = {
                'run_id': entry['run_id'], 'started_at': entry['started_at'], 'ended_at': entry['ended_at'],
                'compared_at': now, 'outcome': 'matched' if outcome['matched'] else 'mismatched', 'reason': '',
                'diff': outcome['diff'], 'flags': list(shadow.get('flags') or [])[:10],
                'intended': [{'step_id': item.get('step_id', ''), 'script_id': item.get('script_id', ''),
                              'args': str(item.get('args') or '')[:120]} for item in (shadow.get('intended') or [])[:6]]}
        elif coverage in ('pending', 'not_finished'):
            if now - float(entry['ended_at']) > SHADOW_PENDING_COMPARE_MAX_SECONDS:
                decided[entry['run_id']] = _skip_entry(entry, 'usage_expired', now)
        else:
            decided[entry['run_id']] = _skip_entry(entry, f'usage_{coverage}', now)
    if not decided:
        return

    # LLM: 只合入仍在队列里、且与当前基线一致的条目。
    # 函数用途: 把比较结论并入影子记录。
    def mutate(rec):
        if rec is None or rec['status'] not in ACTIVE_STATUSES:
            return None
        keep = []
        for entry in rec['compare_queue']:
            outcome = decided.get(entry['run_id'])
            if outcome is None:
                keep.append(entry)
            elif entry.get('baseline_logic_version') == rec['baseline']['logic_version']:
                rec = apply_round_outcome(rec, outcome)
        rec['compare_queue'] = keep
        return rec

    _update_record(repository, job_id, mutate, now=now)


# LLM: 差异通知每 24 小时最多一次，且只在出现了比上次通知更新的差异时发；先发通知后记时间（失败也记，避免每拍重试）。
# 函数用途: 按需给用户发影子差异通知。
def _maybe_notify_divergence(repository, job: dict, record: dict, *, now: float) -> None:
    if not divergence_notice_due(record, now=now):
        return
    divergence = record.get('last_divergence') or {}
    summary = (f"监控 {job.get('alias') or job['job_id']}（{job.get('name', '')}）的影子运行出现差异，仍保持影子比对、未切换："
               f"{divergence.get('diff') or '无详情'}。用 /schedule shadow {job.get('alias') or job['job_id']} 查看最近 10 轮。")
    receipt = _notify(repository, job, event_type='monitor_shadow_diverged', summary=summary,
                      dedupe_key=f"monitor_shadow_diverged:{job['job_id']}:{divergence.get('run_id', '')}", now=now)
    _update_record(repository, record['job_id'], lambda rec: rec and {
        **rec, 'last_divergence_notice_at': now,
        'notices': [*rec.get('notices', []), {'kind': 'diverged', 'at': now, **receipt}][-SHADOW_NOTICE_LOG_ENTRIES:]},
        now=now)


# LLM: 通知走监控自己的会话（通知接管会话 > 来源会话 > 监控会话），写一条观察并唤醒主 agent 转告用户（TUI 与飞书同一机制，
#   参照重启通知）；都不存在时回落到本 owner 最近的会话。失败只返回回执，不抛异常。
# 函数用途: 把影子切换或差异事实通知给监控所属用户。
def _notify(repository, job: dict, *, event_type: str, summary: str, dedupe_key: str, now: float) -> dict:
    try:
        from .delivery_policy import _repository_delivery_agent

        store = _repository_delivery_agent(repository).conversation_store
        binding = job.get('notification_binding') if isinstance(job.get('notification_binding'), dict) else {}
        candidates = [binding.get('source_thread_id'), job.get('source_thread_id'), job.get('thread_id')]
        thread_id, route = next(((item, 'monitor') for item in candidates
                                 if isinstance(item, str) and item and store.threads.load(item) is not None), ('', ''))
        if not thread_id:
            latest = store.threads.list(limit=1)
            thread_id, route = (latest[0].thread_id, 'owner_latest') if latest else ('', '')
        if not thread_id:
            return {'status': 'skipped', 'reason': 'no_thread'}
        shared = {'thread_id': thread_id, 'urgency': 'normal', 'metadata': {'job_id': job['job_id'], 'event': event_type}}
        store.wakes.append_observation(
            {**shared, 'event_type': event_type, 'requires_main_agent': True, 'summary': summary, 'now': now},
            {**shared, 'reason': event_type, 'summary': summary, 'dedupe_key': dedupe_key, 'now': now})
        return {'status': 'written', 'route': route, 'thread_id': thread_id}
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响切换结论，回执记在影子记录里。
        _LOGGER.warning('MONITOR_SHADOW_NOTIFY_FAILED job_id=%s error_type=%s', job.get('job_id'), type(exc).__name__)
        return {'status': 'failed', 'reason': type(exc).__name__}


# LLM: 切换：现读监控，逻辑版本与影子比对的基线不同就不切换（改为重新计数）；先在记录里写 switch_pending（含归档），
#   再经原 update_job 一次写入执行目标 + 描述（R2，by agent，"影子运行达标后自动切换"），最后记 switched 并通知。
#   任一步崩溃后下一拍由 _finish_pending_switch 按监控实际执行目标收尾，不会重复切换或误判为"被修改"。
# 函数用途: 影子达标后自动切换监控执行目标。
def _perform_switch(agent, repository, job_id: str, record: dict, *, now: float) -> str:
    from ..assets.asset_description import description_view
    from .monitor_state import MonitorAssetChange, monitor_logic_version, read_description_block

    job = repository.get_job(job_id)
    baseline = record['baseline']['logic_version']
    if monitor_logic_version(job) != baseline:
        _restart_after_edit(repository, job_id, monitor_logic_version(job), now=now)
        return 'edited'
    view = description_view(read_description_block(repository.root, job_id, owner=repository.owner))
    archive = {'archived_at': now, 'expires_at': now + SHADOW_ARCHIVE_RETENTION_SECONDS,
               'job': {key: deepcopy(job.get(key)) for key in (
                   'prompt', 'schedule', 'execution_target', 'precheck', 'postcheck', 'skill_refs', 'uses', 'rule_uses',
                   'rules')},
               'description': {'text': view['text'], 'revision': view['revision']}}
    counters = dict(record['counters'])
    pending = {'at': now, 'archive': archive, 'counters': counters,
               'prior_change_revision': (job.get('attention') or {}).get('change_revision', 0)}
    marked = _update_record(repository, job_id, lambda rec: rec if rec is None or rec['status'] not in ACTIVE_STATUSES
                            or rec['baseline']['logic_version'] != baseline else {**rec, 'switch_pending': pending}, now=now)
    if not marked or marked.get('switch_pending') != pending:
        return 'skipped'
    hours = max(0.0, (now - float(counters.get('streak_started_at') or now)) / 3600.0)
    candidate = record['candidate']
    detail = (f"执行目标由原定义改为 workflow:{candidate['id']} v{candidate['version']}，"
              f"连续一致 {counters['consecutive_matched']} 轮、{hours:.1f} 小时，一致率 100%")
    change = MonitorAssetChange(description=record['description_after_switch'], require_description=True, by_kind='agent',
                                change_summary='影子运行达标后自动切换', notice_detail=detail)
    target = deepcopy(record['candidate']['execution_target'])
    patch = _target_patch(job, {'execution_target': target, 'use_llm': False, 'tool': None})
    updated = _update_job_fresh(repository, job_id, patch, change, job, baseline)
    if updated is None:
        _update_record(repository, job_id, lambda rec: rec and {**rec, 'switch_pending': None}, now=now)
        _restart_after_edit(repository, job_id, monitor_logic_version(repository.get_job(job_id)), now=now)
        return 'edited'
    return _finalize_switch(repository, job_id, updated, pending, now=now)


# LLM: 收尾只在记录仍挂着同一 switch_pending 时写 switched；通知正文含轮数、一致率与改动内容，告知可一步回退。
# 函数用途: 记切换完成并通知用户。
def _finalize_switch(repository, job_id: str, updated: dict, pending: dict, *, now: float) -> str:
    from .monitor_state import monitor_logic_version

    counters = pending.get('counters') or {}
    hours = max(0.0, (float(pending['at']) - float(counters.get('streak_started_at') or pending['at'])) / 3600.0)
    if 'prior_change_revision' in pending:
        revision = (updated.get('attention') or {}).get('change_revision', 0)
        receipt = {'status': 'queued' if revision > pending['prior_change_revision'] else 'unchanged',
                   'route': 'monitor', 'revision': revision}
    else:
        # 升级前已提交的切换没有通用提醒，仍需完成当时的投递。
        record = read_shadow_record(repository.root, job_id, owner=repository.owner) or {}
        candidate = record.get('candidate') or {}
        alias = updated.get('alias') or job_id
        summary = (f"监控 {alias}（{updated.get('name', '')}）影子运行达标，已自动切换：执行目标由提示词/原目标改为 "
                   f"workflow:{candidate.get('id')} v{candidate.get('version')}；连续一致 {counters.get('consecutive_matched', 0)} 轮、"
                   f"{hours:.1f} 小时，一致率 100%；监控描述已同步更新。需要时说“回退 {alias} 的影子切换”即可一步回退。")
        receipt = _notify(repository, updated, event_type='monitor_shadow_switched', summary=summary,
                          dedupe_key=f'monitor_shadow_switched:{job_id}:{pending["at"]}', now=now)

    # LLM: 只认同一次 switch_pending。
    # 函数用途: 生成切换完成后的影子记录。
    def mutate(rec):
        if rec is None or rec.get('switch_pending') != pending:
            return None
        rec.update(status='switched', reason='影子运行达标后自动切换', switch_pending=None, active=None, compare_queue=[],
                   archive=pending['archive'])
        rec['switch'] = {'at': now, 'logic_version_after': monitor_logic_version(updated), 'version_after': int(updated['version']),
                         'consecutive_matched': counters.get('consecutive_matched', 0), 'compared': counters.get('compared', 0),
                         'matched': counters.get('matched', 0), 'hours': round(hours, 2)}
        rec['notices'] = [*rec.get('notices', []), {'kind': 'switched', 'at': now, **receipt}][-SHADOW_NOTICE_LOG_ENTRIES:]
        return rec

    _update_record(repository, job_id, mutate, now=now)
    return 'switched'


# LLM: 上一拍写了 switch_pending 但没记完：监控执行目标已是候选就补记 switched（含通知），否则清掉 pending 继续比对。
# 函数用途: 收尾中断的自动切换。
def _finish_pending_switch(agent, repository, job_id: str, job: dict, record: dict, *, now: float) -> str:
    target = _current_target(job)
    candidate = record['candidate']['execution_target']
    if (target.get('asset_id'), target.get('pinned_version')) == (candidate.get('asset_id'), candidate.get('pinned_version')):
        return _finalize_switch(repository, job_id, job, record['switch_pending'], now=now)
    pending = record['switch_pending']
    _update_record(repository, job_id, lambda rec: {**rec, 'switch_pending': None}
                   if rec is not None and rec.get('switch_pending') == pending else None, now=now)
    return 'switch_cleared'


# LLM: 只扫描本轮 srun 的索引行（1 MiB 以上的索引先查既有偏移页，不可用时从 S3 扫描标记续读，没有可用标记才在预算内
#   整读；超时返回 None，调用方把本轮记跳过），按调用身份合并 tool_call/tool_output 两类行，保留命令、工作目录、时间、
#   输出摘要与输出路径。index_paths 给出时只查这些索引（调用方已知本轮所在的索引文件），否则查 owner 全部索引。
# 函数用途: 取一轮生产里的 shell 工具调用及其输出引用。
def _production_calls(owner_home, run_id: str, started_at: float, *, deadline: float,
                      index_paths=None) -> list[dict] | None:
    from ..assets import usage_store as usage
    from ..common.tool_output_paths import tool_output_index_paths_for_lookup

    anchor = Path(owner_home).expanduser().resolve(strict=False)
    wanted, ids, floor = frozenset({run_id.encode()}), frozenset({run_id}), float(started_at) - 300.0
    calls, marks = {}, None
    for path in tool_output_index_paths_for_lookup(Path(owner_home), index_paths=index_paths):
        if usage._sealed_before(path.name, floor):
            continue
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        except OSError:
            continue
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime < floor:
                continue
            tracked = info.st_size >= 1024 * 1024
            rows = usage._page_rows(anchor, path, [run_id], deadline) if tracked and path.is_relative_to(anchor) else None
            if rows is None:
                start = 0
                if tracked:
                    # 偏移页只覆盖 16 MiB 以上且已建页的部分；不可用时从 S3 使用账的扫描标记（本轮开始前已读到的位置）续读。
                    marks = _index_marks(owner_home) if marks is None else marks
                    key = path.relative_to(anchor).as_posix() if path.is_relative_to(anchor) else str(path)
                    start, _keep = usage._scan_start(marks.get(key), info, descriptor, floor, rewind_bytes=64 * 1024)
                lines, _end = usage._scan_index_rows(descriptor, start, info.st_size, wanted, deadline=deadline)
                if lines is None:
                    return None
                rows = []
                for line in lines:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
            for row in rows:
                _merge_call(calls, row, ids, usage)
        finally:
            os.close(descriptor)
    return sorted(calls.values(), key=lambda call: call['at'])


# LLM: S3 使用账记下的索引扫描标记（{索引相对路径: {id, marks}}）只读取出；没有使用账或读失败时为空。
# 函数用途: 读取 S3 的索引扫描标记。
def _index_marks(owner_home) -> dict:
    import sqlite3

    from ..assets.asset_usage import _reader
    from ..assets.usage_store import _state

    try:
        with _reader(owner_home) as conn:
            return _state(conn, 'index_marks', {}) if conn is not None else {}
    except sqlite3.Error:
        return {}


# LLM: 身份、工具、命令、工作目录与时间直接取 S3 抽取的同一解析（_call_from_index_row），所以这里给正文配对算出的脚本路径
#   与生产轮次里的脚本路径永远同一口径（含 run_command 的 working_dir）；同一调用的多行按先到先得补齐字段。
# 函数用途: 把一条索引行并入本轮调用表。
def _merge_call(calls: dict, row, wanted: frozenset, usage) -> None:
    parsed = usage._call_from_index_row(row, wanted)
    if parsed is None or not parsed[1]['call_id']:
        return
    info = parsed[1]
    call = calls.setdefault(info['call_id'], {'tool': info['tool'], 'command': '', 'cwd': '', 'at': 0.0, 'sha256': '',
                                              'path': '', 'operation_id': ''})
    call['command'] = call['command'] or info['command']
    call['cwd'] = call['cwd'] or info['cwd']
    call['at'] = call['at'] or info['at']
    operation = row.get('tool_operation') if isinstance(row.get('tool_operation'), dict) else {}
    if isinstance(operation.get('operation_id'), str) and operation['operation_id'] and not call['operation_id']:
        call['operation_id'] = operation['operation_id']
    digest = str(row.get('sha256') or '').removeprefix('sha256:')
    if len(digest) == 64 and not call['sha256']:
        call['sha256'] = digest
    if isinstance(row.get('path'), str) and row['path'] and not call['path']:
        call['path'] = row['path']


# LLM: 生产 run_command 的正文在 owner 运行库的工具操作结论里（索引行只带 tool_operation 引用，output_externalized=false
#   时没有输出文件）；只读连接按 operation_id 取一行，外置字段按原回执还原，取命令展示的标准输出。读不到返回 None。
# 函数用途: 按工具操作编号读取一次生产命令的标准输出。
def _operation_stdout(owner_home: Path, operation_id: str) -> str | None:
    import sqlite3
    from contextlib import closing

    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..runtime_db.schema import runtime_db_path
    from ..runtime_db.tool_result_blobs import rehydrate_tool_result

    path = runtime_db_path(owner_home)
    if not operation_id or not path.is_file() or path.is_symlink():
        return None
    try:
        with closing(open_budgeted_sqlite(path, path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
            row = conn.execute('SELECT outcome_json FROM tool_operations WHERE operation_id=?', (operation_id,)).fetchone()
        result = json.loads(row[0]).get('result') if row and isinstance(row[0], str) else None
    except (sqlite3.Error, ValueError, AttributeError):
        return None
    if not isinstance(result, dict):
        return None
    result = rehydrate_tool_result(result, owner_home)
    envelope = result.get('result_envelope') if isinstance(result.get('result_envelope'), dict) else {}
    display = envelope.get('display') if isinstance(envelope.get('display'), dict) else {}
    if isinstance(display.get('stdout'), str):
        return display['stdout']
    return result.get('stdout') if isinstance(result.get('stdout'), str) else None


# LLM: 先按工具操作编号读运行库里的命令标准输出，再按摘要读工具结果库（含当天已打包段），最后读 owner 根内的输出文件；
#   JSON 信封取 stdout/output/content 文本。
# 函数用途: 读取一次生产调用的输出正文。
def _call_body(owner_home, call: dict) -> str | None:
    from ..common.nofollow_fs import read_bytes_beneath
    from ..runtime_db.tool_result_blobs import read_tool_result_body

    data, root = None, Path(owner_home).expanduser().resolve(strict=False)
    stdout = _operation_stdout(root, str(call.get('operation_id') or ''))
    if stdout is not None:
        return stdout
    if call.get('sha256'):
        try:
            data = read_tool_result_body(root, call['sha256'])
        except (OSError, ValueError):
            data = None
    if data is None and call.get('path'):
        target = Path(call['path']).expanduser().resolve(strict=False)
        if target.is_relative_to(root):
            try:
                data = read_bytes_beneath(root, target.relative_to(root).parts, max_bytes=SHADOW_FACT_BODY_MAX_SIZE * 16)
            except (OSError, ValueError):
                data = None
    if data is None:
        return None
    text = data.decode('utf-8', errors='replace')
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict):
        for key in ('stdout', 'output', 'content', 'text'):
            if isinstance(parsed.get(key), str):
                return parsed[key]
    return text


# LLM: 生产调用正文按 (路径, 规范化参数) 与同键出现次序对应到索引里的调用：与 S3 同一分类函数重算，不靠时间猜；
#   调用表只在第一次需要正文时读一次（2 秒预算）。
# 函数用途: 生成"按生产调用取输出正文"的回调。
def _body_lookup(owner_home, entry: dict, production: list[dict]):
    from ..assets.usage_fingerprints import classify_shell_call

    cache: dict = {}

    # LLM: 第 n 次出现的同键调用对应第 n 个同键分类记录。
    # 函数用途: 取一条生产调用的输出正文。
    def body_of(invocation):
        if 'pairs' not in cache:
            pairs: dict = {}
            calls = _production_calls(owner_home, entry['run_id'], float(entry['started_at']),
                                      deadline=time.monotonic() + 2.0)
            cache['pairs'] = None if calls is None else pairs
            for call in calls or ():
                if call['tool'] not in _SHELL_TOOLS or not call['command']:
                    continue
                for item in classify_shell_call(call['command'], cwd=call['cwd'], workspace_root=call['cwd']):
                    if item['kind'] == 'script':
                        pairs.setdefault((item['path'], item['args']), []).append(call)
        if cache['pairs'] is None:
            raise _ProductionUnavailable('SHADOW_PRODUCTION_UNAVAILABLE: 生产调用正文暂不可读')
        key = (invocation.get('path'), invocation.get('args'))
        occurrence = sum(1 for row in production[:next((index for index, row in enumerate(production) if row is invocation),
                                                        len(production))]
                         if (row.get('path'), row.get('args')) == key)
        matches = cache['pairs'].get(key) or []
        return _call_body(owner_home, matches[occurrence]) if occurrence < len(matches) else None

    return body_of


# LLM: 在守护工位里按步骤顺序驱动候选工作流的固定版本：纯节点照常算；脚本节点按 replay/run/block；模型分析节点真实调用
#   （分析器禁止调用工具）；agent_task、通知、审批、工具、HTTP、子工作流一律拦截并记录意图。用 ephemeral 调试运行，
#   不写 RunStore、摘要、版本或任何外部业务；run 节点换成只能写临时目录的严格沙箱执行器。
# 函数用途: 执行一轮影子，返回步骤结论、影子侧调用、意图记录与事实取值。
def execute_shadow_round(agent, handler, owner_home, record: dict, claim: dict) -> dict:
    from ..assets.asset_usage import round_invocations
    from ..assets.skill_adapter import get_owner_skill_descriptor
    from ..workflows.engine import WorkflowEngine
    from ..workflows.models import WorkflowRunRecord, payload
    from ..workflows.script_runner import ScriptRunner

    owner_home = Path(owner_home)
    candidate = record['candidate']
    definition = _candidate_definition(owner_home, candidate['execution_target'])
    production = round_invocations(owner_home, claim['run_id'])
    engine = WorkflowEngine(owner_home, analysis_handler=handler, skill_details_resolver=lambda references: [
        get_owner_skill_descriptor(owner_home, reference, include_body=True) for reference in references])
    sandboxed = ScriptRunner(owner_home, use_sandbox=True, strict_sandbox=True, restrict_to_roots=True)
    run = WorkflowRunRecord(f'shadow-{uuid.uuid4().hex[:12]}', definition['descriptor']['id'], '', 'debug', 'running',
                            time.time(), 0, 0, inputs=payload(candidate.get('inputs') or {}), ephemeral_debug=True)
    context = _ShadowContext(engine, sandboxed, definition, run, record.get('step_policies') or {}, production,
                             _body_lookup(owner_home, {'run_id': claim['run_id'], 'started_at': claim['started_at']},
                                          production), record['parity'])
    params = {'run_id': run.workflow_run_id, 'task_id': f"shadow:{record['job_id']}:{claim['run_id']}",
              'run_request_id': run.workflow_run_id, 'task_attributes': {}}
    bound = agent is not None and handler is not None
    if bound:
        agent._current_run_params = params
    started = time.monotonic()
    try:
        context.drive()
    finally:
        if bound:
            try:
                del agent._current_run_params
            except AttributeError:
                pass
    steps = {step_id: {**info, 'output': context.outputs.get(step_id)} for step_id, info in context.steps.items()}
    return {'status': context.status, 'error': context.error, 'duration_seconds': round(time.monotonic() - started, 3),
            'steps': context.steps, 'invocations': context.invocations[:200], 'intended': context.intended[:50],
            'fact_values': {fact['name']: shadow_fact_value(fact, steps) for fact in record['parity']['facts']},
            'flags': sorted(context.flags)}


# LLM: 单轮影子执行的可变状态（只在一个守护工位里使用，不跨线程共享）。
# 类用途: 按步骤执行候选工作流并累积影子结果。
class _ShadowContext:
    # LLM: 构造只保存依赖，不执行。
    # 函数用途: 绑定引擎、严格沙箱执行器、定义、运行与本轮生产调用。
    def __init__(self, engine, sandboxed, definition, run, policies, production, body_of, parity):
        self.engine, self.sandboxed, self.definition, self.run = engine, sandboxed, definition, run
        self.policies, self.production, self.body_of, self.parity = policies, production, body_of, parity
        self.outputs, self.steps, self.invocations, self.intended = {}, {}, [], []
        self.blocked, self.flags, self.replayed = set(), set(), {}
        self.status, self.error = 'succeeded', ''

    # LLM: 与正式驱动同一顺序与条件语义；任一步失败即停（on_error=skip 的记跳过继续）。
    # 函数用途: 逐步执行候选工作流。
    def drive(self) -> None:
        from dataclasses import replace

        from ..workflows.conditions import ConditionIndeterminate, evaluate_condition
        from ..workflows.engine import _pending
        from ..workflows.models import payload

        for raw in self.definition['steps']:
            spec = payload(raw)
            step_id, mode = spec['step_id'], str(spec.get('mode') or '')
            record = replace(_pending(spec), status='running', started_at=time.time(), input_snapshot=payload(self.run.inputs))
            info = {'mode': mode, 'policy': '', 'outcome': '', 'status': '', 'exit_code': None, 'error': ''}
            try:
                matched = not spec.get('condition') or evaluate_condition(spec['condition'], self.outputs, self.run.inputs)
            except ConditionIndeterminate:
                info.update(status='failed', outcome='failed', error='CONDITION_INDETERMINATE')
                self._fail(step_id, info)
                return
            if not matched:
                info.update(status='skipped', outcome='skipped')
                self.steps[step_id] = info
                continue
            if _references(spec, self.blocked):
                self.flags.add(step_id)
            try:
                output = self._step(spec, record, info)
            except (InterruptedError, KeyboardInterrupt, SystemExit, _ProductionUnavailable):
                raise
            except Exception as exc:  # noqa: BLE001 - 与正式驱动一致：步骤异常即该步失败。
                info.update(status='failed', outcome=info['outcome'] or 'failed',
                            error=str(getattr(exc, 'error_code', '') or type(exc).__name__))
                output = None
            if info['status'] == 'failed' and spec.get('on_error') == 'skip':
                info['status'] = 'skipped'
            self.steps[step_id] = info
            if info['status'] == 'failed':
                self._fail(step_id, info)
                return
            if info['status'] != 'skipped':
                self.outputs[step_id] = payload(output if isinstance(output, dict) else {})

    # LLM: 失败即停，记录首个失败步骤与错误码。
    # 函数用途: 结束本轮影子为失败。
    def _fail(self, step_id: str, info: dict) -> None:
        self.steps[step_id] = info
        self.status, self.error = 'failed', f"{step_id}: {info.get('error') or 'failed'}"

    # LLM: 按节点类别分派；返回步骤输出，info 原地写入策略/结论/状态。
    # 函数用途: 执行一个步骤。
    def _step(self, spec: dict, record, info: dict):
        mode, script_id = info['mode'], str(spec.get('script_id') or '')
        if mode in PURE_MODES or mode == 'script_transform' and not script_id:
            return self._perform(spec, record, info, allow=False, outcome='executed')
        if mode in ANALYSIS_MODES:
            return self._perform(spec, record, info, allow=True, outcome='executed')
        if mode in SCRIPT_MODES and script_id:
            return self._script(spec, record, info, script_id)
        self._perform(spec, record, info, allow=False, outcome='blocked')
        self.blocked.add(spec['step_id'])
        self.intended.append({'step_id': spec['step_id'], 'mode': mode, 'script_id': script_id,
                              'inputs_preview': _preview(record.input_snapshot)})
        info.update(policy='block', outcome='blocked', status='succeeded')
        return {}

    # LLM: 走引擎原单步执行（ephemeral 调试运行）；allow=False 时非纯节点只渲染输入不执行。
    # 函数用途: 用引擎执行一个步骤并读回状态与输出。
    def _perform(self, spec: dict, record, info: dict, *, allow: bool, outcome: str):
        self.engine._perform(record, spec, self.outputs, self.definition, self.run, record_summary=False,
                             allow_side_effects=allow)
        # 脚本失败在 on_error=escalate_to_agent 下停在 paused_for_resume（等人接手），只有分析节点主动暂停才算成功。
        paused_ok = record.status == 'paused_for_resume' and not record.error_code and info['mode'] in ANALYSIS_MODES
        status = 'succeeded' if record.status in ('succeeded', 'escalated_recovered') or paused_ok else (
            'skipped' if record.status == 'skipped' else 'failed')
        execution = record.escalation_result.get('script_execution') if isinstance(record.escalation_result, dict) else None
        info.update(outcome=outcome, status=status, error=record.error_code if status == 'failed' else '',
                    exit_code=(execution or {}).get('exit_code', info.get('exit_code')))
        return record.output_snapshot

    # LLM: 脚本节点：block 给中性输出并记意图；replay 复用本轮生产同一脚本同一规范化参数调用的退出码与输出（找不到或输出
    #   不合合同时按 fallback）；run 只在严格沙箱里执行（只读步骤）。hybrid 的模型分析部分随后真实执行。
    # 函数用途: 按策略执行一个脚本步骤。
    def _script(self, spec: dict, record, info: dict, script_id: str):
        from ..workflows.models import payload

        policy = self.policies.get(spec['step_id']) or {'policy': 'block', 'fallback': 'block', 'production_paths': []}
        choice = policy['policy']
        info['policy'] = choice
        if choice == 'run':
            return self._run(spec, record, info, script_id)
        self._perform(spec, record, info, allow=False, outcome='rendered')
        args = shadow_args(record.input_snapshot)
        invocation = {'step_id': spec['step_id'], 'script_id': script_id, 'args': args, 'policy': choice}
        output = None
        if choice == 'replay':
            output = self._replay(spec, script_id, args, policy, info)
            if output is None and policy['fallback'] == 'run':
                return self._run(spec, record, info, script_id, outcome='fallback_run')
        if output is None:
            output = neutral_output(self._contract(script_id))
            self.blocked.add(spec['step_id'])
            info.update(outcome='blocked' if choice == 'block' else 'fallback_blocked', status='succeeded', exit_code=None)
            invocation['policy'] = 'block'
            self.intended.append({'step_id': spec['step_id'], 'mode': info['mode'], 'script_id': script_id, 'args': args,
                                  'inputs_preview': _preview(record.input_snapshot)})
        self.invocations.append(invocation)
        if info['mode'] != 'hybrid' or info['status'] == 'failed':
            return output
        return self._hybrid_analysis(spec, record, info, payload(output))

    # LLM: 只有显式只读的步骤才会走到这里；执行器换成严格沙箱（只写本次临时目录，平台沙箱不可用即拒绝），用完恢复。
    # 函数用途: 在严格沙箱里真实执行一个只读脚本步骤。
    def _run(self, spec: dict, record, info: dict, script_id: str, *, outcome: str = 'executed'):
        from dataclasses import replace

        from ..workflows.engine import _pending
        from ..workflows.models import payload

        fresh = replace(_pending(spec), status='running', started_at=time.time(), input_snapshot=payload(self.run.inputs))
        original, self.engine.runner = self.engine.runner, self.sandboxed
        try:
            output = self._perform(spec, fresh, info, allow=True, outcome=outcome)
        finally:
            self.engine.runner = original
        self.invocations.append({'step_id': spec['step_id'], 'script_id': script_id,
                                 'args': shadow_args(fresh.input_snapshot), 'policy': 'run'})
        return output

    # LLM: 生产侧候选：资产 ID 等于 script_id，或路径命中本步/效果脚本声明的生产路径；同键第 n 次回放用第 n 次生产调用。
    # 函数用途: 回放本轮生产里同一脚本调用的退出码与输出，找不到返回 None。
    def _replay(self, spec: dict, script_id: str, args: str, policy: dict, info: dict):
        from ..workflows.script_runner import parse_script_output

        paths = list(policy.get('production_paths') or [])
        for effect in self.parity['effect_scripts']:
            if effect['script_id'] == script_id:
                paths.extend(effect['production_paths'])
        matches = [row for row in self.production if production_refers(row, script_id, paths) and row.get('args') == args]
        index = self.replayed.get((script_id, args), 0)
        if index >= len(matches):
            info['error'] = 'REPLAY_NO_IDENTICAL_CALL'
            return None
        row = matches[index]
        body = self.body_of(row)
        if body is None:
            info['error'] = 'REPLAY_BODY_UNAVAILABLE'
            return None
        output, error = parse_script_output(body, self._contract(script_id))
        if error:
            info['error'] = 'REPLAY_OUTPUT_CONTRACT_MISMATCH'
            return None
        self.replayed[(script_id, args)] = index + 1
        exit_code = row.get('exit_code')
        accepted = policy.get('accept_exit_codes') or [0]
        info.update(outcome='replayed', exit_code=exit_code, error='',
                    status='succeeded' if exit_code is None or exit_code in accepted else 'failed')
        if info['status'] == 'failed':
            info['error'] = 'REPLAYED_EXIT_NONZERO'
        return output

    # LLM: hybrid 的分析部分与引擎 _perform 同一路径：脚本输出并入上下文、过分析闸、真实调用分析器。
    # 函数用途: 执行 hybrid 步骤的模型分析部分。
    def _hybrid_analysis(self, spec: dict, record, info: dict, script_output: dict):
        from ..workflows.analysis_gate import apply_analysis_gate
        from ..workflows.models import AnalysisContext

        context = AnalysisContext({**self.outputs, spec['step_id']: script_output}, self.run.inputs, record.input_snapshot,
                                  data_sources=self.engine._sources(self.definition))
        record.status = 'running'
        if apply_analysis_gate(record, spec, self.run.steps):
            info['status'] = 'failed' if record.status == 'failed' else 'succeeded'
            return record.output_snapshot
        self.engine._analysis_step(record, spec, context, run=self.run)
        info['status'] = 'succeeded' if record.status in ('succeeded', 'paused_for_resume') else 'failed'
        info['error'] = record.error_code if info['status'] == 'failed' else ''
        return record.output_snapshot

    # LLM: 输出合同取当前登记的固定脚本元数据；读不到按空合同（中性输出为空对象）。
    # 函数用途: 取脚本输出合同。
    def _contract(self, script_id: str) -> dict:
        try:
            contract = self.engine._script_metadata(script_id).get('io_contract', {})
        except Exception:  # noqa: BLE001 - 合同读不到只影响中性输出的键。
            return {}
        return contract if isinstance(contract, dict) else {}


# LLM: 步骤定义里任何位置引用了被拦截步骤的 step_id（输入映射、条件、配置）即视为消费了被拦截结果。
# 函数用途: 判断一个步骤是否引用了被拦截的步骤输出。
def _references(spec: dict, blocked: set) -> bool:
    if not blocked:
        return False
    text = json.dumps({key: spec.get(key) for key in ('inputs_map', 'condition', 'config', 'foreach')}, ensure_ascii=False,
                      default=str)
    return any(f'"step_id": "{step_id}"' in text for step_id in blocked)


# LLM: 意图记录只留脱敏后的前 200 字输入预览。
# 函数用途: 生成被拦截步骤的输入预览。
def _preview(inputs) -> str:
    from ..workflows.models import redact_bearer_values

    try:
        return json.dumps(redact_bearer_values(inputs), ensure_ascii=False, default=str)[:200]
    except (TypeError, ValueError):
        return ''


# LLM: /schedule <ID> 详情里的一行；没有影子记录返回空串。
# 函数用途: 生成监控详情的影子状态行。
def shadow_status_line(agent, repository, job_id: str, *, now=None) -> str:
    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if record is None:
        return ''
    rounds, hours = _thresholds(agent, record)
    return status_line(record, now=_now(now), min_rounds=rounds, min_hours=hours, fmt=fmt_time)


# LLM: /schedule shadow <ID> 的正文；没有影子记录给固定提示。
# 函数用途: 生成影子比较明细文本。
def shadow_rounds_text(agent, repository, job_id: str, *, now=None) -> str:
    record = read_shadow_record(repository.root, job_id, owner=repository.owner)
    if record is None:
        return '该监控没有影子运行记录。'
    rounds, hours = _thresholds(agent, record)
    return '\n'.join(rounds_lines(record, now=_now(now), min_rounds=rounds, min_hours=hours, fmt=fmt_time))
