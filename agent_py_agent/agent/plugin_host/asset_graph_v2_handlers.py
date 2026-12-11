# LLM: 资产可见范围与源码权限全部沿旧 Broker（plugin_host_broker_topics 的 asset_topology/query_assets/grant_asset_source），
#   owner 只取宿主解析的有效 owner（含 as_user 与飞书作用域 owner），payload 不能改变身份；写动作走原幂等回执门 _once，
#   保存走 S2 原工具保存路径（R2 描述作用域、工作流草稿、expected_revision CAS），监控经接口只读；候选动作惰性路由到 S5。
#   领域错误一律转成 HostAPIError（outcome=not_started，未写入）；未知异常交 dispatch 按写/读映射。
# 模块用途: 实现资产图 v2 动作 assets.list/get/topology/flow/usage/save 与 assets.candidates.*。
from __future__ import annotations

import importlib
import time
from pathlib import Path
from types import SimpleNamespace

from .action_specs import action_spec, required_capabilities
from .action_specs_asset_graph import ASSET_GRAPH_ACTIONS
from .contracts import DomainResult
from .conversations import BoundCursor, read_context
from .errors import HostAPIError
from .schemas import PAGE_MAX_BYTES, canonical_json, thaw

ASSET_KINDS = ('monitor', 'workflow', 'script', 'skill')
_KIND_RANK = {kind: rank for rank, kind in enumerate(ASSET_KINDS)}
_SAVE_KINDS = ('workflow', 'script', 'skill')
_CANDIDATE_KINDS = ('script', 'workflow', 'skill')
# 列表行里描述与简介最多带的字符数；全文用 assets.get。
_LIST_TEXT_SIZE = 200
# 列表单页 JSON 预算：页大小之外再按字节截页，给外壳和 meta 留余量。
_PAGE_BUDGET_BYTES = PAGE_MAX_BYTES - 16 * 1024
# 游标有效期（秒），与宿主 CursorCodec 一致；续页不延长。
_CURSOR_TTL_SECONDS = 900
# 列表快照最多在本进程留几份（每份是一次翻页会话第一页算出的全部行），超出丢最早的。
_LIST_SNAPSHOT_COUNT = 16
_LIST_SNAPSHOTS: dict[str, tuple[float, list]] = {}
_PAGE_DISPLAY = '插件页面'
_STATUS = {
    'ASSET_NOT_FOUND': 404, 'ASSET_KIND_INVALID': 400, 'FLOW_ROOT_UNSUPPORTED': 400,
    'ASSET_DESCRIPTION_STALE': 400, 'ASSET_DESCRIPTION_INVALID': 400, 'ASSET_DEFINITION_INVALID': 400,
    'ASSET_READ_ONLY': 403, 'ASSET_REVISION_CONFLICT': 409, 'ASSET_REVISION_REQUIRED': 409,
    'CANDIDATE_NOT_FOUND': 404, 'CANDIDATE_ALREADY_SETTLED': 409, 'INVALID_SCHEMA': 400,
}
_MESSAGES = {
    'ASSET_NOT_FOUND': '资产不存在，或不在当前 owner 下。',
    'ASSET_KIND_INVALID': 'kind 只能是 monitor、workflow、script 或 skill（按动作要求）。',
    'FLOW_ROOT_UNSUPPORTED': '流程图起点只能是 monitor 或 workflow。',
    'ASSET_DESCRIPTION_STALE': '改了逻辑但没有同步提交新的 description。',
    'ASSET_DESCRIPTION_INVALID': '描述为空、只有空白，或超过 4000 字。',
    'ASSET_DEFINITION_INVALID': '资产定义没通过校验。',
    'ASSET_READ_ONLY': '这个资产不能由当前 owner 通过本接口修改。',
    'ASSET_REVISION_CONFLICT': 'expected_revision 和当前版本不一致，请重新读取后再提交。',
    'ASSET_REVISION_REQUIRED': '资产正被其他资产引用，修改时必须带 expected_revision。',
    'CANDIDATE_NOT_FOUND': '候选不存在。',
    'CANDIDATE_ALREADY_SETTLED': '候选已经固化或被拒绝。',
}


# LLM: 只给宿主固定文案或调用方给的短文本，消息不超过 HostAPIError 的 256 字上限，不带路径与正文。
# 函数用途: 生成未写入的结构化领域错误。
def _error(code: str, message: str | None = None) -> HostAPIError:
    return HostAPIError(code, _STATUS.get(code, 400), 'not_started', (message or _MESSAGES.get(code, '请求不符合资产接口要求。'))[:256])


# LLM: 读动作按需核分页编解码器，写动作核原幂等回执服务；候选动作的 S5 模块在调用时才导入，缺失时报 HOST_NOT_READY。
# 函数用途: 核对资产图动作在本组合根是否接齐依赖。
def asset_graph_ready(action, ports) -> bool:
    if action not in ASSET_GRAPH_ACTIONS:
        return False
    if action in ('assets.list', 'assets.candidates.list'):
        return getattr(ports.conversation, 'cursor_codec', None) is not None
    if action_spec(action).requires_idempotency:
        services = getattr(ports.observations, 'services', None)
        return callable(getattr(getattr(services, 'resources', None), 'paths_for', None))
    return True


# LLM: 直接调用也复核来源、AND 能力和闭合参数；写动作在原幂等门内执行，回执重放前复验来源。
# 函数用途: 在宿主解析的有效 owner 上执行一个资产图动作。
def call_asset_graph(authorized, ports):
    action = authorized.call.action
    if action not in ASSET_GRAPH_ACTIONS:
        raise HostAPIError('UNSUPPORTED_ACTION')
    context = read_context(authorized)
    if not required_capabilities(action, authorized.call.payload) <= authorized.binding.capabilities:
        raise HostAPIError('CAPABILITY_DENIED', 403)
    payload = action_spec(action).validate_payload(thaw(authorized.call.payload))
    request = SimpleNamespace(authorized=authorized, context=context, ports=ports, payload=payload,
                              home=Path(context.owner_home.home_dir), owner_id=context.owner_home.owner_id)
    handler = _HANDLERS[action]
    if not action_spec(action).requires_idempotency:
        return handler(request)
    from .capabilities_v2_handlers import _once

    return _once(authorized, context, ports.observations.services, lambda: handler(request), lambda saved: None)


# LLM: 纯函数；非文本返回空串。
# 函数用途: 截取有界文本。
def _text(value, limit=_LIST_TEXT_SIZE) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ''


# LLM: 非法 kind 一律报 ASSET_KIND_INVALID（不是 schema 错误），合法集合由动作决定。
# 函数用途: 校验 kind。
def _kind(value, allowed=ASSET_KINDS) -> str:
    if value not in allowed:
        raise _error('ASSET_KIND_INVALID')
    return value


# LLM: 只数 AssetRefs 的列表字段（workflows/scripts/skills/monitors），去重后计数。
# 函数用途: 计算拓扑节点的被引用数。
def _used_by_count(node) -> int:
    used_by = node.get('used_by') if isinstance(node, dict) else None
    if not isinstance(used_by, dict):
        return 0
    return len({(key, item) for key, items in used_by.items() if isinstance(items, list) for item in items})


# LLM: 源码权限沿旧 Broker 的 grant_asset_source 判据，输入换成 v2 已批准能力集合。
# 函数用途: 判断本次调用能否看到脚本代码与 skill 正文。
def _include_source(authorized) -> bool:
    from ..plugin_host_broker_topics import grant_asset_source

    return grant_asset_source(SimpleNamespace(activation={'host_api': tuple(authorized.binding.capabilities)}))


# LLM: 可见范围唯一来源是旧 Broker 的 asset_topology（本 owner 四类权威存储），缺失节点不算资产。
# 函数用途: 读取本 owner 的资产拓扑。
def _topology(request, root=None) -> dict:
    from ..plugin_host_broker_topics import asset_topology

    return asset_topology(request.home, request.owner_id, root)


# LLM: 别名只在调度监控里按精确别名匹配；找不到时原样返回，交后续按 ID 判不存在。
# 函数用途: 把监控别名解析成 job_id。
def _monitor_id(request, value: str) -> str:
    jobs = _jobs(request)
    if value in jobs or value.startswith('job_'):
        return value
    return next((job_id for job_id, job in jobs.items() if job.get('alias') == value), value)


# LLM: 一次请求内只读一次调度账本；读不到按没有调度监控处理（绑定型监控仍由 Broker 拓扑给出）。
# 函数用途: 返回本 owner 未删除的调度 job。
def _jobs(request) -> dict:
    cached = getattr(request, 'jobs', None)
    if cached is None:
        from ..assets.asset_graph_reads import scheduler_jobs

        try:
            cached = scheduler_jobs(request.home)
        except (OSError, ValueError):
            cached = {}
        request.jobs = cached
    return cached


# LLM: 监控取调度旁路文件、工作流/脚本取 S2 旁路文件（只 owner 层），skill 用描述符里的预览块；按种类批量读。
# 函数用途: 批量读取列表行需要的描述块 {(kind, id): block}。
def _description_blocks(request, nodes) -> dict:
    from ..assets.description_scope import read_description_blocks
    from ..scheduler.monitor_state import read_description_blocks as read_monitor_blocks

    blocks = {}
    monitors = [node['id'] for node in nodes if node['kind'] == 'monitor' and node['id'] in _jobs(request)]
    for job_id, block in read_monitor_blocks(request.home / 'data' / 'scheduler', monitors).items():
        blocks[('monitor', job_id)] = block
    for kind in ('workflow', 'script'):
        ids = [node['id'] for node in nodes if node['kind'] == kind and node.get('scope_layer', 'owner') == 'owner']
        for asset_id, block in read_description_blocks(request.home, kind, ids).items():
            blocks[(kind, asset_id)] = block
    return blocks


# LLM: 列表只带描述前 200 字与 description_truncated，不带历史；skill 没有显式块时取 SKILL.md 描述（目录里的 skill
#   显式块只有前 200 字预览）。另返回可读到的全文，供 query 过滤。
# 函数用途: 生成一行的描述字段与用于搜索的描述全文。
def _list_description(node, block) -> tuple[dict, str]:
    from ..assets.asset_description import public_description_fields
    from ..assets.description_scope import skill_description_fields

    if node['kind'] == 'skill':
        fields = skill_description_fields(node)
        preview = (node.get('metadata') or {}).get('asset_description')
        truncated = isinstance(preview, dict) and preview.get('truncated') is True
    else:
        metadata = node.get('metadata') if isinstance(node.get('metadata'), dict) else {}
        fields = public_description_fields(block if block is not None else metadata.get('asset_description'))
        truncated = len(fields['description']) > _LIST_TEXT_SIZE
    full = fields['description']
    fields['description'] = full[:_LIST_TEXT_SIZE]
    return {**fields, 'description_truncated': truncated}, full


# LLM: 监控状态取调度 job（active/paused；已删除的不在列表里），绑定型监控按计划开关；其余按启用位。
# 函数用途: 返回一行的状态文本。
def _status(request, node) -> str:
    if node['kind'] == 'monitor':
        job = _jobs(request).get(node['id'])
        if job is not None:
            return str(job.get('status') or '')
        schedule = (node.get('metadata') or {}).get('schedule_spec')
        return 'active' if isinstance(schedule, dict) and schedule.get('enabled') else 'paused'
    return 'enabled' if node.get('enabled', True) is not False else 'disabled'


# LLM: 工作流、固定脚本优先发布历史的版本号（与 /workflow、/script 一致），监控是逻辑版本，skill 用描述符版本。
# 函数用途: 返回一行的版本文本。
def _version(request, node) -> str:
    if node['kind'] in ('workflow', 'script') and node.get('scope_layer', 'owner') == 'owner':
        from ..assets.asset_graph_reads import published_version

        return published_version(request.home, node['kind'], node['id'], node.get('version'))
    return str(node.get('version') or '')


# LLM: 简表只取 S3 汇总里最常用的几项；S3 读失败时该行不带 usage，不影响列表。
# 函数用途: 生成一行的使用统计简表。
def _usage_brief(request, kind, asset_id, window_days=7):
    try:
        usage = _usage(request, kind, asset_id, window_days)
    except Exception:  # noqa: BLE001 - 使用统计是派生视图，读不到时只省略该字段。
        return None
    if kind == 'monitor':
        failed = next((row['rounds'] for row in usage.get('by_outcome', ()) if row.get('key') == 'failed'), 0)
        return {'window_days': window_days, 'rounds': usage.get('rounds', 0), 'failed_rounds': failed,
                'avg_seconds': usage.get('avg_seconds', 0)}
    if kind == 'skill':
        return {'window_days': window_days, **{key: usage.get(key, 0) for key in
                                               ('active_uses', 'distinct_tasks', 'carried_injections')}}
    return {'window_days': window_days, 'runs': usage.get('runs', 0), 'failures': usage.get('failures', 0),
            'last_status': usage.get('last_status', '')}


# LLM: 监控走 monitor_usage，其余走 asset_usage；都是 S3 只读查询。
# 函数用途: 读取一个资产的完整使用统计。
def _usage(request, kind, asset_id, window_days):
    from ..assets.asset_usage import asset_usage, monitor_usage

    if kind == 'monitor':
        return monitor_usage(request.home, asset_id, window_days=window_days)
    return asset_usage(request.home, kind, asset_id, window_days=window_days)


# LLM: 过滤与排序在全量可见资产上做；游标锚点是上一页最后一行的排序键（种类、名字小写、ID），续页不受中间增删影响；
#   页大小之外按 JSON 字节截页，使用统计只为本页行计算。
# 函数用途: 列出资产（assets.list）。
def _list(request) -> DomainResult:
    payload = request.payload
    kind = payload['kind'] if payload['kind'] == 'all' else _kind(payload['kind'])
    include = set(payload['include'])
    cursor = BoundCursor(_codec(request), request.authorized, request.context,
                         {key: value for key, value in payload.items() if key != 'cursor'})
    saved = cursor.decode(payload.get('cursor'))
    snapshot = saved['anchor'].get('snapshot') if saved else None
    cached = _LIST_SNAPSHOTS.get(snapshot) if isinstance(snapshot, str) else None
    rows = cached[1] if cached is not None and cached[0] > time.time() else _list_rows(request, kind, include)
    if cached is None or cached[0] <= time.time():
        snapshot = _remember_rows(rows)
    after = tuple(saved['anchor']['after']) if saved else None
    page, size = [], 64
    for key, row in rows:
        if after is not None and key <= after:
            continue
        if len(page) >= payload['limit']:
            break
        row = dict(row)
        if 'usage' in include:
            brief = _usage_brief(request, row['kind'], row['id'])
            if brief is not None:
                row['usage'] = brief
        size += len(canonical_json(row).encode()) + 1
        if page and size > _PAGE_BUDGET_BYTES:
            break
        page.append((key, row))
    more = bool(page) and page[-1][0] < rows[-1][0]
    expires = saved['expires'] if saved else time.time() + _CURSOR_TTL_SECONDS
    next_cursor = cursor.encode({'after': list(page[-1][0]), 'snapshot': snapshot}, 0, expires) if more else None
    return DomainResult(200, {'items': [row for _key, row in page], 'next_cursor': next_cursor})


# LLM: 第一页把过滤、排序后的全部行留在本进程（按随机快照号），同一翻页会话的后续页直接复用，不再解码全部资产；
#   快照随游标一起过期，进程重启或被挤出时按锚点重算（仍按排序键续页，不重复不遗漏已有行）。
# 函数用途: 登记一份列表快照并返回快照号。
def _remember_rows(rows) -> str:
    import secrets

    snapshot = secrets.token_hex(8)
    _LIST_SNAPSHOTS[snapshot] = (time.time() + _CURSOR_TTL_SECONDS, rows)
    try:
        while len(_LIST_SNAPSHOTS) > _LIST_SNAPSHOT_COUNT:
            _LIST_SNAPSHOTS.pop(next(iter(_LIST_SNAPSHOTS)), None)
    except (RuntimeError, StopIteration):
        pass
    return snapshot


# LLM: 可见资产来自 Broker 拓扑；状态与 query 在这里过滤，描述字段按 include 预先放进行里。
# 函数用途: 计算列表的全部行 [(排序键, 行)]，按排序键升序。
def _list_rows(request, kind, include) -> list:
    payload = request.payload
    nodes = [node for node in _topology(request)['nodes']
             if not node.get('missing') and (kind == 'all' or node['kind'] == kind)]
    query = payload.get('query', '').casefold()
    described = 'description' in include or bool(query)
    blocks = _description_blocks(request, nodes) if described else {}
    rows = []
    for node in nodes:
        row = {'kind': node['kind'], 'id': node['id'], 'name': _text(node.get('name'), 120) or node['id'],
               'version': _version(request, node), 'status': _status(request, node),
               'summary': _text(node.get('summary')), 'used_by_count': _used_by_count(node)}
        if node['kind'] == 'monitor':
            row['alias'] = str(_jobs(request).get(node['id'], {}).get('alias')
                               or (node.get('metadata') or {}).get('alias') or '')
        description, full = _list_description(node, blocks.get((node['kind'], node['id']))) if described else ({}, '')
        if payload.get('status') and row['status'] != payload['status']:
            continue
        if query and not any(query in text.casefold() for text in (
                row['id'], row['name'], row.get('alias', ''), row['summary'], full)):
            continue
        if 'description' in include:
            row.update(description)
        rows.append(((_KIND_RANK[row['kind']], row['name'].casefold(), row['id']), row))
    rows.sort(key=lambda item: item[0])
    return rows


# LLM: 与审计 Bot 同一来源：会话端口上的宿主 CursorCodec；缺失时未就绪。
# 函数用途: 取得分页编解码器。
def _codec(request):
    codec = getattr(request.ports.conversation, 'cursor_codec', None)
    if codec is None:
        raise HostAPIError('HOST_NOT_READY', 503)
    return codec


# LLM: 详情沿旧 Broker query_assets（同一可见范围与源码权限），再补描述、被引用数、监控逻辑字段与按需的使用统计；
#   描述块不重复放在 metadata 里。
# 函数用途: 读取一个资产的详情（assets.get）。
def _get(request) -> DomainResult:
    from ..plugin_host_broker_topics import query_assets

    payload = request.payload
    kind = _kind(payload['kind'])
    asset_id = _monitor_id(request, payload['id']) if kind == 'monitor' else payload['id']
    try:
        detail = query_assets(request.home, request.owner_id, 'assets.get', {'kind': kind, 'id': asset_id},
                              include_asset_source=_include_source(request.authorized))
    except (FileNotFoundError, KeyError):
        detail = None
    if not isinstance(detail, dict):
        raise _error('ASSET_NOT_FOUND')
    include = set(payload['include'])
    asset = dict(detail)
    metadata = dict(asset.get('metadata') or {})
    block = metadata.pop('asset_description', None)
    asset['metadata'] = metadata
    asset['used_by_count'] = _used_by_count(detail)
    asset.update(_detail_description(request, kind, asset_id, detail, block, 'description_history' in include))
    if kind == 'monitor' and asset_id in _jobs(request):
        asset.update(_monitor_fields(request, asset_id))
    elif kind in ('workflow', 'script'):
        asset['version'] = _version(request, detail)
        if kind == 'workflow':
            asset['draft'] = _has_draft(request, asset_id)
    if 'usage' in include:
        asset['usage'] = _usage(request, kind, asset_id, 7)
    if kind == 'skill':
        asset['lifecycle'] = _skill_lifecycle(request, asset_id, asset.get('usage'))
    return DomainResult(200, {'asset': asset})


# LLM: 监控与工作流/脚本读旁路文件全文；skill 读 skill_meta 显式块，没有时取 SKILL.md 描述。
# 函数用途: 生成详情的描述字段（可带历史）。
def _detail_description(request, kind, asset_id, detail, block, history) -> dict:
    from ..assets.asset_description import public_description_fields
    from ..assets.description_scope import read_description_block, skill_description_fields

    if kind == 'skill':
        from ..assets.skill_adapter import _owner_skill_directory, _sidecar

        fields = skill_description_fields(detail, include_history=history)
        try:
            meta = _sidecar(_owner_skill_directory(request.home, detail))
        except (OSError, ValueError, KeyError, TypeError):
            meta = {}
        explicit = meta.get('asset_description') if isinstance(meta.get('asset_description'), dict) else None
        if explicit is not None:
            fields = {**public_description_fields(explicit, include_history=history), 'description_origin': 'block'}
        return fields
    if kind in ('workflow', 'script') and detail.get('scope_layer', 'owner') == 'owner':
        block = read_description_block(request.home, kind, asset_id)
    return public_description_fields(block, include_history=history)


# LLM: 字段与 S1 工具 get 同源：逻辑版本、声明的 uses、创建依据、每条规则的计划/目标/uses/通知方式。
# 函数用途: 生成调度监控详情的逻辑字段。
def _monitor_fields(request, job_id) -> dict:
    from ..assets.asset_graph_reads import monitor_view
    from ..assets.descriptor import execution_target_label

    job = _jobs(request)[job_id]
    view = monitor_view(job_id, job, None)
    rules = job.get('rules') if isinstance(job.get('rules'), list) and job.get('rules') else [job]
    schedules = [rule.get('schedule') if isinstance(rule, dict) else None for rule in rules]
    return {'alias': view['alias'], 'status': view['status'], 'logic_version': int(view['version']),
            'version': view['version'], 'creation_basis': view['creation_basis'] or None, 'uses': view['uses'],
            'rules': [{'id': row['id'], 'name': row['name'], 'enabled': row['enabled'], 'use_llm': row['use_llm'],
                       'schedule': _schedule(schedule), 'schedule_text': row['schedule_text'],
                       'execution_target': execution_target_label(row['target']) or None,
                       'uses': row['uses'], 'delivery': {'mode': row['delivery_mode']}}
                      for row, schedule in zip(view['rules'], schedules, strict=False)],
            'refs': view['refs']}


# LLM: 只回显计划的结构字段，不带运行锚点以外的内部状态。
# 函数用途: 生成规则计划的公开字段。
def _schedule(schedule) -> dict:
    if not isinstance(schedule, dict):
        return {}
    return {key: schedule[key] for key in ('kind', 'every_seconds', 'expression', 'at', 'timezone') if key in schedule}


# LLM: 只读草稿叶元信息；坏草稿按没有处理。
# 函数用途: 判断工作流有没有未发布草稿。
def _has_draft(request, workflow_id) -> bool:
    from ..assets.revision_history import get_draft

    try:
        return get_draft(request.home, 'workflow', workflow_id) is not None
    except (OSError, ValueError):
        return False


# LLM: 只有学习来的 skill 有生命周期（S3 汇总里的 lifecycle），其它为 None；读失败按 None。
# 函数用途: 返回 skill 的生命周期字段。
def _skill_lifecycle(request, skill_id, usage):
    if isinstance(usage, dict):
        return usage.get('lifecycle')
    try:
        return _usage(request, 'skill', skill_id, 7).get('lifecycle')
    except Exception:  # noqa: BLE001 - 生命周期是派生字段，读不到时为 None。
        return None


# LLM: 节点只保留键、种类、ID、名字、版本、启用、缺失、成环与被引用数，避免整份描述符撑破单页上限；边原样。
# 函数用途: 返回资产依赖图（assets.topology）。
def _topology_action(request) -> DomainResult:
    root = request.payload.get('root')
    if root is not None:
        kind, _, asset_id = root.partition(':')
        _kind(kind)
        if kind == 'monitor':
            root = f'monitor:{_monitor_id(request, asset_id)}'
    try:
        result = _topology(request, root)
    except ValueError:
        if root is None:
            raise
        raise _error('ASSET_NOT_FOUND') from None
    if root is not None and any(node['key'] == root and node.get('missing') for node in result['nodes']):
        raise _error('ASSET_NOT_FOUND')
    nodes = [{'key': node['key'], 'kind': node['kind'], 'id': node['id'], 'name': _text(node.get('name'), 120) or node['id'],
              'version': str(node.get('version') or ''), 'enabled': node.get('enabled', True) is not False,
              'missing': node.get('missing') is True, 'in_cycle': node.get('in_cycle') is True,
              'used_by_count': _used_by_count(node)} for node in result['nodes']]
    return DomainResult(200, {'nodes': nodes, 'edges': result['edges'], 'cycles': result['cycles'],
                              'has_cycles': result['has_cycles']})


# LLM: 只读加载器，一次请求内每类清单至多读一次；脚本与 skill 走列表（不读代码与正文），描述按需单读。
# 类用途: 为 asset_flow.build_asset_flow 提供本 owner 的监控、工作流、资产、观测与清单。
class _FlowLoader:
    def __init__(self, request):
        self.request = request
        self.scripts = None
        self.skills = None

    def monitor(self, job_id):
        from ..assets.asset_graph_reads import monitor_view
        from ..scheduler.monitor_state import monitor_description_block

        job = _jobs(self.request).get(job_id)
        return None if job is None else monitor_view(job_id, job, monitor_description_block(self.request.home, job_id))

    def workflow(self, workflow_id):
        from ..assets.asset_graph_reads import owner_workflow, workflow_view
        from ..assets.description_scope import read_description_block

        definition = owner_workflow(self.request.home, workflow_id)
        if definition is None:
            return None
        return workflow_view(self.request.home, definition, read_description_block(self.request.home, 'workflow', workflow_id))

    def _script_rows(self):
        if self.scripts is None:
            from ..assets.script_store import ScriptStore

            try:
                self.scripts = {row['id']: row for row in ScriptStore(self.request.home).list_scripts()}
            except (OSError, ValueError, KeyError):
                self.scripts = {}
        return self.scripts

    def _skill_rows(self):
        if self.skills is None:
            from ..assets.skill_adapter import list_owner_skill_descriptors

            try:
                self.skills = {row['id']: row for row in list_owner_skill_descriptors(self.request.home)}
            except (OSError, ValueError, KeyError):
                self.skills = {}
        return self.skills

    def asset(self, kind, asset_id):
        from ..assets.asset_graph_reads import published_version
        from ..assets.description_scope import read_description_block, skill_description_fields

        if kind == 'workflow':
            row = self.workflow(asset_id)
            return None if row is None else {'kind': kind, 'id': asset_id, 'name': row['name'], 'version': row['version'],
                                             'description': row['description']}
        if kind == 'script':
            row = self._script_rows().get(asset_id)
            if row is None:
                return None
            owner_layer = row.get('scope_layer', 'owner') == 'owner'
            block = read_description_block(self.request.home, 'script', asset_id) if owner_layer else None
            from ..assets.asset_description import description_view

            return {'kind': kind, 'id': asset_id, 'name': row.get('name') or asset_id,
                    'version': published_version(self.request.home, 'script', asset_id, row.get('version')) if owner_layer
                    else str(row.get('version') or ''), 'description': description_view(block)['text']}
        if kind == 'skill':
            row = self._skill_rows().get(asset_id)
            if row is None:
                return None
            return {'kind': kind, 'id': asset_id, 'name': row.get('name') or asset_id, 'version': str(row.get('version') or ''),
                    'description': skill_description_fields(row)['description']}
        return None

    def observed(self, job_id, window_days):
        from ..assets.asset_usage import observed_refs

        return observed_refs(self.request.home, job_id, window_days=window_days)

    def catalog(self):
        from ..assets.workflow_store import WorkflowStore

        try:
            workflows = [(item.descriptor.id, item.descriptor.name) for item in WorkflowStore(self.request.home).list_workflows()]
        except (OSError, ValueError, KeyError):
            workflows = []
        return ([('workflow', asset_id, name) for asset_id, name in workflows]
                + [('script', asset_id, row.get('name') or asset_id) for asset_id, row in self._script_rows().items()]
                + [('skill', asset_id, row.get('name') or asset_id) for asset_id, row in self._skill_rows().items()])


# LLM: 起点只认 monitor/workflow；监控可用别名。图的字节预算按单页上限留出外壳余量，超限截断并给 FLOW_TRUNCATED。
# 函数用途: 返回以监控或工作流为起点的流程图（assets.flow）。
def _flow(request) -> DomainResult:
    from ..assets.asset_flow import FLOW_ROOT_KINDS, AssetFlowError, build_asset_flow

    root = request.payload['root']
    kind = _kind(root['kind'])
    if kind not in FLOW_ROOT_KINDS:
        raise _error('FLOW_ROOT_UNSUPPORTED')
    asset_id = _monitor_id(request, root['id']) if kind == 'monitor' else root['id']
    try:
        flow = build_asset_flow(kind, asset_id, _FlowLoader(request),
                                observed_window_days=request.payload['observed_window_days'],
                                expand_subworkflows=request.payload['expand_subworkflows'],
                                include_observed=request.payload['include_observed'], max_bytes=_PAGE_BUDGET_BYTES)
    except AssetFlowError as error:
        raise _error(error.code) from None
    return DomainResult(200, flow)


# LLM: 与 Broker 拓扑同一组权威存储、同一默认根逐个查（不为一次存在性判断解码全部资产）：工作流、固定脚本含全局层，
#   skill 只认 owner 自己的根，监控认调度 job 与绑定。
# 函数用途: 判断一个资产对本 owner 是否可见。
def _exists(request, kind, asset_id) -> bool:
    try:
        if kind == 'monitor':
            if asset_id in _jobs(request):
                return True
            from ..assets.monitor_adapter import get_monitor_descriptor

            return get_monitor_descriptor(request.home, asset_id) is not None
        if kind == 'workflow':
            from ..assets.workflow_store import WorkflowStore

            return WorkflowStore(request.home).get_workflow(asset_id) is not None
        if kind == 'script':
            from ..assets.script_store import ScriptStore

            return ScriptStore(request.home).get_script(asset_id) is not None
        from ..assets.skill_adapter import get_owner_skill_descriptor

        return get_owner_skill_descriptor(request.home, asset_id) is not None
    except (FileNotFoundError, KeyError, ValueError):
        return False


# LLM: 存在性沿 Broker 可见范围（监控另认调度 job 与别名），使用统计来自 S3 派生库，provenance 标 projection。
# 函数用途: 返回一个资产的使用统计（assets.usage）。
def _usage_action(request) -> DomainResult:
    payload = request.payload
    kind = _kind(payload['kind'])
    asset_id = _monitor_id(request, payload['id']) if kind == 'monitor' else payload['id']
    if not _exists(request, kind, asset_id):
        raise _error('ASSET_NOT_FOUND')
    return DomainResult(200, _usage(request, kind, asset_id, payload['window_days']), provenance='projection')


# LLM: 把原存储与 S2 写入口的错误翻成接口错误码；只认消息开头的结构化错误码，其它校验失败归为定义不合法。
# 函数用途: 把保存路径抛出的异常转成未写入的 HostAPIError。
def _save_error(error) -> HostAPIError:
    code = getattr(error, 'code', None) or getattr(error, 'error_code', None)
    text = str(error)
    if not isinstance(code, str):
        code = next((name for name in ('ASSET_REVISION_CONFLICT', 'REVISION_CONFLICT', 'ASSET_DESCRIPTION_STALE',
                                       'ASSET_DESCRIPTION_INVALID', 'ASSET_REVISION_REQUIRED') if text.startswith(name)), '')
    code = {'REVISION_CONFLICT': 'ASSET_REVISION_CONFLICT'}.get(code, code)
    if code in _STATUS and code != 'INVALID_SCHEMA':
        return _error(code)
    return _error('ASSET_DEFINITION_INVALID')


# LLM: 只改描述（不给 definition）走 S2 set_asset_description（by_kind=user）；给了 definition 时工作流/脚本走 S2 原工具保存
#   路径：R2 描述作用域在原存储锁内判定、expected_revision 在原存储 CAS；draft 只对工作流有效且不发布。监控只读。
# 函数用途: 保存工作流、固定脚本或 skill 描述（assets.save）。
def _save(request) -> DomainResult:
    from ..assets.asset_description import DESCRIPTION_MAX_SIZE, AssetDescriptionError

    payload = request.payload
    kind = _kind(payload['kind'])
    if kind not in _SAVE_KINDS:
        raise _error('ASSET_READ_ONLY', '监控在本接口只读，请在对话里让 agent 修改。')
    description = payload.get('description')
    if description is not None and (not description.strip() or len(description.strip()) > DESCRIPTION_MAX_SIZE):
        raise _error('ASSET_DESCRIPTION_INVALID')
    definition = payload.get('definition')
    if definition is None and description is None:
        raise HostAPIError('INVALID_SCHEMA', 400, 'not_started', 'definition 和 description 至少要给一个。')
    if payload['draft'] and kind != 'workflow':
        raise _error('ASSET_DEFINITION_INVALID', '只有工作流可以存草稿。')
    if definition is not None and kind == 'skill':
        raise _error('ASSET_DEFINITION_INVALID', 'skill 只能通过本接口修改描述。')
    if payload['draft'] and definition is None:
        raise _error('ASSET_DEFINITION_INVALID', '存草稿需要 definition。')
    try:
        if definition is None:
            from ..assets.asset_descriptions import set_asset_description

            saved = set_asset_description(request.home, kind, payload['id'], description, by_kind='user',
                                          by_display=_PAGE_DISPLAY, expected_revision=payload.get('expected_revision'))
            return DomainResult(200, {'asset': {'kind': kind, 'id': payload['id']}, 'revision': saved['revision'],
                                      'description_revision': saved['description_revision'], 'draft': False})
        if kind == 'workflow':
            return _save_workflow(request, payload, definition, description)
        return _save_script(request, payload, definition, description)
    except HostAPIError:
        raise
    except (AssetDescriptionError, ValueError, TypeError, KeyError, PermissionError) as error:
        raise _save_error(error) from None


# LLM: 草稿走工具 _save_lenient_draft（不写正式目录、调度读不到）。正式保存等于"存草稿再发布"而不留草稿：先用同一
#   宽松规范（描述符缺的列表/对象键补空值、缺名用 ID、剥离宿主 metadata）得到平铺定义，再经 _from_flat 走严格 codec，
#   最后在描述作用域内走工具 _save_definition（R2 与 expected_revision 都在原存储锁内判定）。
# 函数用途: 保存工作流定义或草稿。
def _save_workflow(request, payload, definition, description) -> DomainResult:
    from ..assets.asset_dependents import (
        lenient_workflow_draft_payload,
        save_lenient_workflow_draft,
        save_workflow_definition,
        workflow_definition_from_flat,
    )
    from ..assets.asset_description import description_view
    from ..assets.description_scope import description_scope, read_description_block

    workflow_id = payload['id']
    if payload['draft']:
        result = save_lenient_workflow_draft(request.home, dict(definition), workflow_id, owner_id=request.owner_id)
        return DomainResult(200, {'asset': {'kind': 'workflow', 'id': workflow_id}, 'revision': None,
                                  'description_revision': description_view(
                                      read_description_block(request.home, 'workflow', workflow_id))['revision'],
                                  'draft': True, 'stripped_metadata_keys': list(result.get('stripped_metadata_keys', ()))})
    flat, stripped = lenient_workflow_draft_payload(dict(definition), workflow_id, owner_id=request.owner_id)
    with description_scope(request.home, 'workflow', workflow_id, description, by_kind='user', by_display=_PAGE_DISPLAY):
        saved = save_workflow_definition(
            request.home, workflow_definition_from_flat(flat).to_dict(), workflow_id,
            payload.get('expected_revision'), owner_id=request.owner_id,
        )
    revision = (saved.get('descriptor') or {}).get('revision', saved.get('revision'))
    return DomainResult(200, {'asset': {'kind': 'workflow', 'id': workflow_id}, 'revision': revision,
                              'description_revision': description_view(
                                  read_description_block(request.home, 'workflow', workflow_id))['revision'],
                              'draft': False, 'stripped_metadata_keys': list(stripped)})


# LLM: 与脚本工具 register/update 同一路径（ScriptsTool._save）：新建需要 descriptor 与 code，更新沿用旧值；描述作用域内保存。
# 函数用途: 保存固定脚本定义。
def _save_script(request, payload, definition, description) -> DomainResult:
    from ..assets.asset_description import description_view
    from ..assets.description_scope import description_scope, read_description_block
    from ..assets.script_store import ScriptStore
    from ..tooling.scripts_tool import ScriptsTool

    script_id = payload['id']
    allowed = {'descriptor', 'code', 'entrypoint', 'interpreter', 'timeout_seconds'}
    if set(definition) - allowed:
        raise _error('ASSET_DEFINITION_INVALID', '脚本 definition 只认 descriptor、code、entrypoint、interpreter、timeout_seconds。')
    tool = ScriptsTool(request.home)
    old = ScriptStore(request.home).get_script(script_id)
    if old is None and not {'descriptor', 'code'} <= set(definition):
        raise _error('ASSET_DEFINITION_INVALID', '新建脚本需要 descriptor 和 code。')
    # 页面保存是宿主登记（definition 不收 effects）：新建记 undeclared、更新沿用原声明，不按模型保存要求补声明。
    params = {**dict(definition), 'script_id': script_id, '_host_registration': True}
    if isinstance(params.get('descriptor'), dict):
        # 与工作流宽松规范同一组缺省：缺的列表/对象键补空值，其余字段仍过原严格 codec。
        params['descriptor'] = {'access_targets': [], 'data_sources': [], 'credential_refs': [], 'io_contract': {},
                                **params['descriptor']}
    if payload.get('expected_revision') is not None:
        params['expected_revision'] = payload['expected_revision']
    with description_scope(request.home, 'script', script_id, description, by_kind='user', by_display=_PAGE_DISPLAY):
        saved = tool._save(params, old)
    return DomainResult(200, {'asset': {'kind': 'script', 'id': script_id}, 'revision': saved.get('revision'),
                              'description_revision': description_view(
                                  read_description_block(request.home, 'script', script_id))['revision'],
                              'draft': False, 'stripped_metadata_keys': list(saved.get('stripped_metadata_keys', ()))})


# LLM: S5 服务在调用时惰性导入；模块或函数缺失按宿主未就绪处理，不伪造空结果。
# 函数用途: 取得 S5 候选服务函数。
def _candidates(name):
    try:
        module = importlib.import_module('agent_py_agent.agent.assets.asset_candidates')
    except ImportError:
        raise HostAPIError('HOST_NOT_READY', 503) from None
    function = getattr(module, name, None)
    if not callable(function):
        raise HostAPIError('HOST_NOT_READY', 503)
    return function


# LLM: 只认异常上的结构化 code 或"CODE: 说明"格式的消息；其它异常原样上抛（读为 STORE_UNAVAILABLE，写为 OUTCOME_UNKNOWN）。
# 函数用途: 把候选服务的拒绝转成接口错误。
def _candidate_error(error):
    import re

    code = getattr(error, 'code', None)
    if not isinstance(code, str):
        match = re.match(r'([A-Z][A-Z0-9_]{2,63}):', str(error))
        code = match.group(1) if match else None
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', code):
        return None
    message = str(error).split(':', 1)[-1].strip() if ':' in str(error) else None
    return HostAPIError(code, _STATUS.get(code, 409 if code.endswith(('SETTLED', 'CONFLICT')) else 400), 'not_started',
                        _MESSAGES.get(code) or (message or '候选操作被拒绝。')[:256])


# LLM: 过滤先在本层核 kind；S5 的不透明游标包进宿主绑定游标（同插件、同 owner、同动作、同过滤），续页不延长期限。
# 函数用途: 列出候选（assets.candidates.list）。
def _candidates_list(request) -> DomainResult:
    payload = request.payload
    if payload.get('kind') is not None:
        _kind(payload['kind'], _CANDIDATE_KINDS)
    source = payload.get('source_monitor')
    if source is not None:
        _kind(source['kind'], ('monitor',))
        source = {'kind': 'monitor', 'id': _monitor_id(request, source['id'])}
    cursor = BoundCursor(_codec(request), request.authorized, request.context,
                         {key: value for key, value in payload.items() if key != 'cursor'})
    saved = cursor.decode(payload.get('cursor'))
    function = _candidates('list_candidates')
    try:
        data = function(request.home, status=payload['status'], kind=payload.get('kind'), source_monitor=source,
                        limit=payload['limit'], cursor=saved['anchor']['domain_cursor'] if saved else None)
    except (ValueError, LookupError) as error:
        mapped = _candidate_error(error)
        if mapped is None:
            raise
        raise mapped from None
    following = data.get('next_cursor')
    expires = saved['expires'] if saved else time.time() + _CURSOR_TTL_SECONDS
    return DomainResult(200, {'items': list(data.get('items', ())),
                              'next_cursor': cursor.encode({'domain_cursor': following}, 0, expires) if following else None})


# LLM: 操作者固定为"用户经插件页面"；名称与描述可覆盖建议值，rewire 只表达意图（影子运行由 S5/S6 决定）。
# 函数用途: 固化或拒绝一个候选（assets.candidates.approve/reject）。
def _candidates_settle(request) -> DomainResult:
    payload = request.payload
    actor = {'kind': 'user', 'display': _PAGE_DISPLAY}
    try:
        if request.authorized.call.action == 'assets.candidates.approve':
            description = payload.get('description')
            if description is not None and not description.strip():
                raise _error('ASSET_DESCRIPTION_INVALID')
            data = _candidates('approve_candidate')(request.home, payload['candidate_id'], name=payload.get('name'),
                                                    description=description, rewire=payload['rewire'], actor=actor)
        else:
            data = _candidates('reject_candidate')(request.home, payload['candidate_id'], reason=payload['reason'],
                                                   actor=actor)
    except HostAPIError:
        raise
    except (ValueError, LookupError) as error:
        mapped = _candidate_error(error)
        if mapped is None:
            raise
        raise mapped from None
    return DomainResult(200, data)


_HANDLERS = {
    'assets.list': _list, 'assets.get': _get, 'assets.topology': _topology_action, 'assets.flow': _flow,
    'assets.usage': _usage_action, 'assets.save': _save, 'assets.candidates.list': _candidates_list,
    'assets.candidates.approve': _candidates_settle, 'assets.candidates.reject': _candidates_settle,
}
