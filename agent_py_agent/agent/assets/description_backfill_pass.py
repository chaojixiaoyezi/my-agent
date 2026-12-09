"""R3 存量描述回填：给没有描述的资产（以及 description_backfill 队列里登记的资产）补写 agent 描述。

分两段，绝不在维护车道上调模型：
- 车道段 run_owner_description_backfill（Gateway owner 维护拍里紧跟使用账刷新；独立 CLI 维护入口同一位置）：
  只按设置开关和本进程内的到期戳决定是否要做，然后列一次资产描述状态、读一次请求队列，选出至多 N 个
  （设置 asset_description_backfill_max_assets，默认 5），交给进程级常驻模型调用池 MODEL_CALL_POOL 后返回。
- 后台段 _run_backfill_job（MODEL_CALL_POOL 工作线程，空 context）：先在本线程上下文里绑定本 owner 当前选中的模型
  （与对话同一解析），再逐个重读资产、组装 W1 快照、生成描述（模型失败或档案解析不了时用确定性模板，改动摘要里写明），
  再经 S1/S2 原描述写入口落盘（by_kind='agent'）：定义 revision（监控为逻辑版本）与描述版本双 CAS，
  期间被改过就跳过；描述来源是 user 的绝不覆盖。只用本 owner 自己的 agent：本机 main 用传入的 agent，作用域 owner
  （飞书等）用 Gateway owner 池里已常驻的该 owner 的 agent；不常驻时本 owner 先不回填，最多等
  DESCRIPTION_BACKFILL_MODEL_WAIT_SECONDS 后才按模板写。
不建线程、不建锁：在途登记用模块级字典 setdefault 判重（每个 owner 至多一个后台作业，全进程至多
DESCRIPTION_BACKFILL_INFLIGHT_COUNT 个），到期戳只在本进程内存里。本进程第一次见到某个 owner 只登记到期戳、等一个间隔
再检查（预热）：每轮对话后都会走维护入口的短命 CLI 进程和启动高峰不会发起后台模型调用（守护线程上的调用会随进程退出被杀掉，
每次启动都重来一遍却永远写不成）；重启后同样先等一个间隔再扫描。
"""
from __future__ import annotations

import contextvars
import logging
import time
from concurrent.futures import CancelledError
from contextlib import ExitStack
from pathlib import Path

from .description_backfill import finish_request, owner_root, pending_requests

_LOGGER = logging.getLogger(__name__)
# 同一 owner 两次回填检查的最短间隔（秒）；与使用账刷新默认间隔相同。
DESCRIPTION_BACKFILL_INTERVAL_SECONDS = 900
# 上次全量扫描已经没有待补资产时，下一次全量扫描的间隔（秒）；请求队列仍按上面的间隔检查。
DESCRIPTION_BACKFILL_IDLE_SECONDS = 6 * 3600
# 全进程同时在跑的回填后台作业数上限（每个作业串行处理一个 owner 的一批资产）。
DESCRIPTION_BACKFILL_INFLIGHT_COUNT = 2
# 本进程到期戳最多记住的 owner 数，超出时丢掉最早的。
_DUE_MAX_OWNERS_COUNT = 4096
_KIND_ORDER = {'monitor': 0, 'workflow': 1, 'script': 2, 'skill': 3}
_SUMMARY = {'model': 'R3 回填：agent 按定义生成描述', 'fallback': 'R3 回填：模型不可用，按定义自动生成（模板）'}
_PURPOSE_SUMMARY = {'backfill': 'R3 回填', 'promotion': '自动固化后重写描述', 'switch': '影子切换后重写描述',
                    'repair': '修复后重写描述'}
# 作用域 owner 的 agent 不在 Gateway 池里常驻时最多等这么久（秒）再按模板写；等的期间本 owner 不回填。
DESCRIPTION_BACKFILL_MODEL_WAIT_SECONDS = 24 * 3600
_NEXT_CHECK: dict[str, float] = {}
_NEXT_SCAN: dict[str, float] = {}
_INFLIGHT: dict[str, object] = {}
_NO_MODEL_SINCE: dict[str, float] = {}


# LLM: 配置读不到时沿默认（开、5 个）；不读任何 owner 数据。
# 函数用途: 读取回填开关与每遍上限。
def backfill_settings(agent) -> tuple[bool, int]:
    from ..capability.runtime_config_reload import CapabilityConfig, capability_config_for_agent

    config = CapabilityConfig()
    if agent is not None:
        try:
            config = capability_config_for_agent(agent)
        except Exception:  # noqa: BLE001 - 配置读不到时沿默认，不影响所在维护入口。
            _LOGGER.debug('ASSET_DESCRIPTION_BACKFILL_CONFIG_UNAVAILABLE', exc_info=True)
    enabled = getattr(config, 'asset_description_backfill_enabled', True) is not False
    limit = getattr(config, 'asset_description_backfill_max_assets', 5)
    return enabled, limit if type(limit) is int and limit > 0 else 0


# LLM: 只用本 owner 自己的 agent 调模型：agent 的 owner 根就是本 owner 时用它；Gateway 的作用域 owner（飞书等）拿到的是
#   本机 main 的 agent，不能拿别的 owner 的模型和账给它写描述，只从 Gateway owner 池里找已经常驻的该 owner 的 agent
#   （只读快照，不构造冷 owner、不刷新池里的先后）。都没有返回 None。
# 函数用途: 返回可代表本 owner 调模型的 agent，没有返回 None。
def _owner_agent(agent, home: Path):
    agent_home = getattr(getattr(agent, 'home_paths', None), 'owner_home_dir', None)
    if agent_home is not None and Path(agent_home).absolute() == home:
        return agent
    active = getattr(getattr(agent, '_owner_pool', None), 'active_agents', None)
    for item in active() if callable(active) else ():
        item_home = getattr(getattr(item, 'home_paths', None), 'owner_home_dir', None)
        if item_home is not None and Path(item_home).absolute() == home:
            return item
    return None


# LLM: 后台线程里没有对话轮次的模型绑定：按本 owner 当前选中的模型档案（与对话同一解析，后台只给 workspace-write 权限）
#   在本线程上下文里绑定，作业结束随 ExitStack 解除。解析不了（没选模型、档案停用）就不绑，生成时模型调用失败按模板写。
#   只读配置、不发模型请求。
# 函数用途: 把 owner 选中的模型绑定到这个 agent 上。
def _bind_selected_model(stack, agent) -> None:
    from ..settings.model_profiles import selected_model_config
    from ..settings.model_scope import model_dependencies_scope, prepare_model_dependencies

    try:
        dependencies = prepare_model_dependencies(agent, selected_model_config(agent), inherited=True)
        if dependencies is not None:
            stack.enter_context(model_dependencies_scope(agent, dependencies))
    except Exception:  # noqa: BLE001 - 档案解析不了只影响本批改用模板，不影响维护拍。
        _LOGGER.debug('ASSET_DESCRIPTION_BACKFILL_MODEL_UNBOUND', exc_info=True)


# LLM: 本进程内存表，超过上限丢最早的键；单线程车道写，极少并发，无锁。
# 函数用途: 记下一个 owner 的下一次到期时间。
def _remember(table: dict, key: str, value: float) -> None:
    table.pop(key, None)
    table[key] = value
    while len(table) > _DUE_MAX_OWNERS_COUNT:
        table.pop(next(iter(table)), None)


# LLM: 请求队列优先（按登记先后），再按种类、ID 取描述来源为 none 的资产；user 写过的请求直接作废，找不到的资产
#   作废请求。返回 (本批工作, 是否还有更多 none 资产)。
# 函数用途: 在维护车道上选出本遍要补写的资产。
def select_backfill_work(home: Path, *, limit: int, scan: bool) -> tuple[list[dict], bool]:
    from .asset_graph_reads import description_states

    requests = pending_requests(home)
    states = {(row['kind'], row['id']): row for row in description_states(home)} if (scan or requests) else {}
    work, chosen = [], set()
    for request in requests:
        if len(work) >= limit:
            break
        state = states.get((request['kind'], request['id']))
        if state is None or state['source'] == 'user':
            finish_request(home, request, done=True)
            continue
        chosen.add((request['kind'], request['id']))
        work.append({**state, 'purpose': request['purpose'], 'reason': request.get('reason', ''), 'request': request})
    missing = sorted((row for key, row in states.items() if row['source'] == 'none' and key not in chosen),
                     key=lambda row: (_KIND_ORDER[row['kind']], row['id'])) if scan else []
    room = max(0, limit - len(work))
    work.extend({**row, 'purpose': 'backfill', 'reason': '', 'request': None} for row in missing[:room])
    return work, len(missing) > room


# LLM: 维护车道入口，永不抛错、不调模型、不取任何调度或存储写锁；预热、到期、开关、在途、容量任一不满足就直接返回。
#   选好的一批交给 MODEL_CALL_POOL（submit 可注入，测试用），提交失败时撤销在途登记。
# 函数用途: 按到期时间为一个 owner 选出待补描述的资产并交后台生成。
def run_owner_description_backfill(agent, home, *, now: float | None = None, submit=None) -> dict:
    try:
        root = owner_root(home)
    except TypeError:
        return {'executed': False, 'reason': 'invalid_home'}
    key, current = str(root), time.time() if now is None else now
    due = _NEXT_CHECK.get(key)
    if due is None:
        _remember(_NEXT_CHECK, key, current + DESCRIPTION_BACKFILL_INTERVAL_SECONDS)
        return {'executed': False, 'reason': 'warming_up'}
    if due > current:
        return {'executed': False, 'reason': 'not_due'}
    try:
        enabled, limit = backfill_settings(agent)
        if not enabled or limit <= 0:
            _remember(_NEXT_CHECK, key, current + DESCRIPTION_BACKFILL_INTERVAL_SECONDS)
            return {'executed': False, 'reason': 'disabled'}
        if key in _INFLIGHT:
            return {'executed': False, 'reason': 'busy'}
        if len(_INFLIGHT) >= DESCRIPTION_BACKFILL_INFLIGHT_COUNT:
            return {'executed': False, 'reason': 'capacity'}
        _remember(_NEXT_CHECK, key, current + DESCRIPTION_BACKFILL_INTERVAL_SECONDS)
        model_agent = _owner_agent(agent, root)
        if model_agent is None and current - _NO_MODEL_SINCE.setdefault(key, current) < DESCRIPTION_BACKFILL_MODEL_WAIT_SECONDS:
            return {'executed': False, 'reason': 'model_deferred'}
        if model_agent is not None:
            _NO_MODEL_SINCE.pop(key, None)
        scan = _NEXT_SCAN.get(key, 0.0) <= current
        work, more = select_backfill_work(root, limit=limit, scan=scan)
        if scan:
            _remember(_NEXT_SCAN, key, current + (DESCRIPTION_BACKFILL_INTERVAL_SECONDS if more
                                                  else DESCRIPTION_BACKFILL_IDLE_SECONDS))
        if not work:
            return {'executed': False, 'reason': 'idle', 'scanned': scan}
        token = object()
        if _INFLIGHT.setdefault(key, token) is not token:
            return {'executed': False, 'reason': 'busy'}

        def job():
            _run_backfill_job(key, token, root, work, model_agent)

        try:
            if submit is not None:
                submit(job)
            else:
                from ..concurrency.work_item_pool import MODEL_CALL_POOL

                MODEL_CALL_POOL.submit(job, context=contextvars.Context())
        except Exception:
            if _INFLIGHT.get(key) is token:
                _INFLIGHT.pop(key, None)
            raise
        return {'executed': True, 'selected': len(work), 'model': model_agent is not None, 'scanned': scan}
    except Exception:  # noqa: BLE001 - 回填是尽力而为的维护任务，任何故障都不能影响所在维护拍。
        _LOGGER.debug('ASSET_DESCRIPTION_BACKFILL_SELECT_FAILED', exc_info=True)
        return {'executed': False, 'reason': 'failed'}


# LLM: 后台线程；取消或中断立刻停止本批（未处理的下一遍再选），其它故障只影响当前资产。结束时只撤销自己的在途登记。
# 函数用途: 逐个生成并写入一批资产描述。
def _run_backfill_job(key: str, token: object, home: Path, work: list[dict], agent) -> list[dict]:
    from ..common.cancellation import ToolCancelled

    results = []
    try:
        with ExitStack() as stack:
            if agent is not None:
                _bind_selected_model(stack, agent)
            for item in work:
                try:
                    outcome = _backfill_one(home, item, agent)
                except (InterruptedError, CancelledError, ToolCancelled):
                    break
                except Exception:  # noqa: BLE001 - 单个资产失败不影响本批其余资产。
                    _LOGGER.debug('ASSET_DESCRIPTION_BACKFILL_ITEM_FAILED', exc_info=True)
                    outcome = 'failed'
                if item.get('request') is not None:
                    finish_request(home, item['request'], done=outcome in ('written', 'skipped_user', 'missing', 'read_only'))
                results.append({'kind': item['kind'], 'id': item['id'], 'outcome': outcome})
    finally:
        if _INFLIGHT.get(key) is token:
            _INFLIGHT.pop(key, None)
    return results


# LLM: 写前用同一读路径重读描述状态：资产没了、来源变成 user、描述版本或定义 token 变了都直接跳过（CAS），
#   快照在这之后组装。模型只在本函数（后台线程）里调用，不持任何锁。
# 函数用途: 为一个资产生成并写入描述，返回结果标签。
def _backfill_one(home: Path, item: dict, agent) -> str:
    from .description_generator import generate_description

    snapshot = _snapshot(home, item)
    if snapshot is None:
        return 'missing'
    state, payload = snapshot
    if state['source'] == 'user':
        return 'skipped_user'
    if state['token'] != item['token'] or state['description_revision'] != item['description_revision']:
        return 'skipped_changed'
    text, origin = generate_description(agent, item['kind'], payload, purpose=item['purpose'],
                                        request_id=f"asset-description-{item['kind']}-{item['id']}"[:128])
    summary = _SUMMARY[origin] if item['purpose'] == 'backfill' else (
        f"{_PURPOSE_SUMMARY.get(item['purpose'], 'R3 回填')}：{'agent 生成' if origin == 'model' else '模型不可用，模板生成'}")
    return _write(home, item, text, summary)


# LLM: 与选择同一判据重读一个资产（监控读一次账本，其余走原存储只读入口），返回 (描述状态, W1 快照)；不存在返回 None。
# 函数用途: 重读一个资产的当前描述状态并组装 W1 快照。
def _snapshot(home: Path, item: dict):
    from .asset_description import description_view
    from .asset_graph_reads import (
        monitor_snapshot,
        monitor_view,
        owner_script,
        owner_skill,
        owner_workflow,
        scheduler_jobs,
        script_snapshot,
        skill_snapshot,
        workflow_snapshot,
        workflow_view,
    )
    from .description_scope import read_description_block, skill_description_fields

    kind, asset_id = item['kind'], item['id']
    if kind == 'monitor':
        from ..scheduler.monitor_state import monitor_description_block, monitor_logic_version

        job = scheduler_jobs(home).get(asset_id)
        if job is None:
            return None
        block = monitor_description_block(home, asset_id)
        view = description_view(block)
        state = {'source': view['source'], 'description_revision': view['revision'], 'token': monitor_logic_version(job)}
        return state, monitor_snapshot(monitor_view(asset_id, job, block), job)
    if kind == 'workflow':
        definition = owner_workflow(home, asset_id)
        if definition is None:
            return None
        block = read_description_block(home, 'workflow', asset_id)
        view = description_view(block)
        state = {'source': view['source'], 'description_revision': view['revision'], 'token': definition.descriptor.revision}
        return state, workflow_snapshot(workflow_view(home, definition, block), definition.descriptor.summary)
    if kind == 'script':
        record = owner_script(home, asset_id)
        if record is None:
            return None
        view = description_view(read_description_block(home, 'script', asset_id))
        state = {'source': view['source'], 'description_revision': view['revision'], 'token': record.get('revision', 0)}
        return state, script_snapshot(record)
    descriptor = owner_skill(home, asset_id, include_body=True)
    if descriptor is None:
        return None
    fields = skill_description_fields(descriptor)
    return {'source': fields['description_source'], 'description_revision': fields['description_revision'],
            'token': descriptor.get('revision', 0)}, skill_snapshot(descriptor)


# LLM: 监控：写前重读 job，记录 version 只取刚读到的值；CAS 冲突时再读一次，逻辑版本与描述版本都没变才重试一次。
#   其余：存储 revision + 描述版本双 CAS。冲突、不存在、只读都按跳过处理，不抛错。
# 函数用途: 经 S1/S2 原写入口写一条 agent 描述，返回结果标签。
def _write(home: Path, item: dict, text: str, summary: str) -> str:
    from .asset_description import AssetDescriptionError

    try:
        if item['kind'] != 'monitor':
            from .asset_descriptions import set_asset_description

            set_asset_description(home, item['kind'], item['id'], text, by_kind='agent', change_summary=summary,
                                  expected_revision=item['token'],
                                  expected_description_revision=item['description_revision'])
            return 'written'
        from ..scheduler.monitor_state import monitor_logic_version, set_monitor_description
        from ..scheduler.repository import SchedulerConflictError, SchedulerNotFoundError
        from .asset_graph_reads import scheduler_jobs

        for _attempt in range(2):
            job = scheduler_jobs(home).get(item['id'])
            if job is None:
                return 'missing'
            if monitor_logic_version(job) != item['token']:
                return 'skipped_changed'
            try:
                set_monitor_description(home, item['id'], text, by_kind='agent', change_summary=summary,
                                        expected_version=job.get('version'),
                                        expected_description_revision=item['description_revision'])
                return 'written'
            except SchedulerConflictError:
                continue
            except SchedulerNotFoundError:
                return 'missing'
        return 'skipped_changed'
    except AssetDescriptionError as error:
        return {'ASSET_NOT_FOUND': 'missing', 'ASSET_READ_ONLY': 'read_only'}.get(error.code, 'skipped_changed')
