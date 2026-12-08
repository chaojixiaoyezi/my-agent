"""资产流程图（assets.flow）：以一个监控或工作流为起点，画出触发、步骤、分支、子工作流、通知和引用的资产。

纯函数模块：只消费调用方（插件宿主资产图处理器）给的加载器，不读写存储、不建锁；只依赖 W0 描述块与标准库。
加载器约定（缺的资产返回 None）：
- monitor(job_id) -> {id, name, alias, version, status, description, rules[{id, name, schedule_text, use_llm,
  target{kind, id} | None, uses[{kind, id}], delivery_mode}], uses[{kind, id}], refs{workflows, scripts, skills}}
  单任务监控的 rules 只有一项，id 为空串。
- workflow(workflow_id) -> {id, name, version, description, steps[步骤字典], edges[{from_step_id, to_step_id, label}]}
- asset(kind, asset_id) -> {kind, id, name, version, description}（kind 为 workflow、script、skill）
- observed(job_id, window_days) -> S3 observed_refs 行 [{kind, id, fingerprint, label, rule_id, count, rounds}]
- catalog() -> [(kind, id, name)]：本 owner 的工作流、固定脚本、skill，供描述引用提示使用
"""
from __future__ import annotations

import json

from .asset_description import mentioned_but_unreferenced

# 流程图节点数硬上限，超出截断并给出 FLOW_TRUNCATED 提示。
FLOW_MAX_NODES_COUNT = 500
# 流程图连线数硬上限，超出截断并给出 FLOW_TRUNCATED 提示。
FLOW_MAX_EDGES_COUNT = 2000
# 子工作流最多展开的层数（根工作流为第 0 层）。
FLOW_SUBWORKFLOW_DEPTH_COUNT = 5
# 节点标签、分支条件标签最多的字符数。
FLOW_LABEL_MAX_SIZE = 80
# 组与步骤说明在流程图里最多带的字符数，全文用 assets.get 读取。
FLOW_DESCRIPTION_PREVIEW_SIZE = 200

FLOW_ROOT_KINDS = ('monitor', 'workflow')
_CONDITION_MODES = frozenset({'condition', 'condition_branch'})
_OPERATORS = {'eq': '=', 'neq': '≠', 'gt': '>', 'gte': '≥', 'lt': '<', 'lte': '≤', 'in': '∈', 'not_in': '∉',
              'regex': '匹配'}


# LLM: 错误码放在消息开头并带冒号，调用方按 code 映射成接口错误。
# 类用途: 流程图起点不合法或不存在时携带稳定错误码。
class AssetFlowError(ValueError):
    # LLM: 只保存调用方给定的稳定错误码。
    # 函数用途: 生成"错误码: 说明"格式的异常。
    def __init__(self, code: str, message: str):
        super().__init__(f'{code}: {message}')
        self.code = code


# LLM: 纯函数；非文本返回空串，只压掉多余空白并截断。
# 函数用途: 生成有界单行文本。
def _line(value, limit: int = FLOW_LABEL_MAX_SIZE) -> str:
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split())[:limit]


# LLM: 纯函数；只用结构化字段渲染，未知形状退回空串，不执行表达式。
# 函数用途: 把一个步骤条件渲染成给人看的短标签。
def condition_label(condition) -> str:
    if isinstance(condition, str):
        return _line(condition)
    if not isinstance(condition, dict):
        return ''
    op = condition.get('op')
    if op in ('and', 'or') and isinstance(condition.get('conditions'), list):
        joiner = ' 且 ' if op == 'and' else ' 或 '
        return _line(joiner.join(filter(None, (condition_label(item) for item in condition['conditions']))))
    ref = condition.get('ref') if op else condition
    subject = ''
    if isinstance(ref, dict):
        subject = '.'.join(str(part) for part in (ref.get('step_id'), ref.get('key')) if part not in (None, ''))
    if op in ('exists', 'not_exists'):
        return _line(f"{subject} {'存在' if op == 'exists' else '不存在'}")
    if op in _OPERATORS:
        return _line(f"{subject} {_OPERATORS[op]} {json.dumps(condition.get('value'), ensure_ascii=False)}")
    if 'equals' in condition:
        return _line(f"{subject} = {json.dumps(condition.get('equals'), ensure_ascii=False)}")
    return ''


# LLM: 状态对象只在一次 build_asset_flow 调用内使用；节点、连线按首次加入的顺序保存，键重复时保留第一次。
# 类用途: 累积流程图的组、节点、连线和提示，并执行数量上限。
class _FlowBuilder:
    # LLM: 只保存加载器与本次参数，不做任何 IO。
    # 函数用途: 初始化空流程图。
    def __init__(self, loader, *, window_days, expand_subworkflows, include_observed):
        self.loader = loader
        self.window_days, self.expand, self.include_observed = window_days, expand_subworkflows, include_observed
        self.groups, self.nodes, self.edges, self.warnings = {}, {}, {}, []
        self.truncated = {'nodes': 0, 'edges': 0}
        self.expanded = {}
        self.assets = {}
        self.declared = set()
        self.monitor_declared = set()
        self.catalog = None

    # LLM: 加载器每个资产只查一次；None 也缓存，避免同一缺失资产反复读盘。
    # 函数用途: 读取并缓存一个被引用资产的轻量信息。
    def asset(self, kind, asset_id):
        key = (kind, asset_id)
        if key not in self.assets:
            self.assets[key] = self.loader.asset(kind, asset_id)
        return self.assets[key]

    # LLM: 组键 kind:id@version；同一组只登记一次，说明只带前 200 字。
    # 函数用途: 登记一个一等公民资产的分组并返回组键。
    def group(self, kind, row):
        version = str(row.get('version') or '')
        key = f"{kind}:{row['id']}@{version}"
        if key not in self.groups:
            text = row.get('description') if isinstance(row.get('description'), str) else ''
            self.groups[key] = {'key': key, 'kind': kind, 'id': row['id'], 'name': _line(row.get('name') or row['id'], 120),
                                'version': version, 'description': text[:FLOW_DESCRIPTION_PREVIEW_SIZE],
                                'description_truncated': len(text) > FLOW_DESCRIPTION_PREVIEW_SIZE}
        return key

    # LLM: 超过节点上限时不加入并计数，调用方据此跳过相关连线；字段按固定顺序写入，值为 None 的不写。
    # 函数用途: 按首次出现顺序加入一个节点，返回节点是否在图里。
    def node(self, key, *, node_type, label, group=None, mode=None, description=None, asset=None,
             ui_position=None, rule_id=None, use_llm=None, delivery_mode=None, missing=None):
        if key in self.nodes:
            return True
        if len(self.nodes) >= FLOW_MAX_NODES_COUNT:
            self.truncated['nodes'] += 1
            return False
        fields = (('type', node_type), ('mode', mode), ('group', group), ('label', label), ('description', description),
                  ('asset', asset), ('ui_position', ui_position), ('rule_id', rule_id), ('use_llm', use_llm),
                  ('delivery_mode', delivery_mode), ('missing', missing))
        self.nodes[key] = {'key': key, **{name: value for name, value in fields if value is not None}}
        return True

    # LLM: 两端都必须已在图里；同一 (from, to, kind, source) 只保留第一次，超过上限计数；空串与 None 字段不写。
    # 函数用途: 加入一条连线。
    def edge(self, start, end, kind, *, label=None, source=None, count=None, rounds=None, rule_id=None):
        if start not in self.nodes or end not in self.nodes:
            return
        key = (start, end, kind, source or '')
        if key in self.edges:
            return
        if len(self.edges) >= FLOW_MAX_EDGES_COUNT:
            self.truncated['edges'] += 1
            return
        fields = (('label', label), ('source', source), ('count', count), ('rounds', rounds), ('rule_id', rule_id))
        self.edges[key] = {'from': start, 'to': end, 'kind': kind,
                           **{name: value for name, value in fields if value not in (None, '')}}

    # LLM: 资产节点键与组键相同；找不到的资产仍画节点（missing=true），并提示一次 ASSET_REF_NOT_FOUND。
    # 函数用途: 加入一个被引用的固定脚本、skill 或未展开的工作流节点，返回节点键。
    def asset_node(self, kind, asset_id):
        row = self.asset(kind, asset_id)
        if row is None:
            key = f'{kind}:{asset_id}@'
            if key not in self.nodes:
                self.warnings.append({'code': 'ASSET_REF_NOT_FOUND', 'kind': kind, 'id': asset_id,
                                      'detail': f'引用的 {kind}:{asset_id} 在当前 owner 下找不到'})
            self.node(key, node_type='asset', label=_line(asset_id), asset={'kind': kind, 'id': asset_id, 'version': ''},
                      missing=True)
            return key
        group = self.group(kind, row)
        self.node(group, node_type='asset', group=group, label=_line(row.get('name') or asset_id),
                  asset={'kind': kind, 'id': asset_id, 'version': str(row.get('version') or '')})
        return group


# LLM: 纯函数；与原存储同一规则去掉可选的 workflow: 前缀，非文本按没有子工作流。
# 函数用途: 规范子工作流引用。
def _workflow_ref(value) -> str:
    if not isinstance(value, str):
        return ''
    return value.split(':', 1)[1] if value.startswith('workflow:') else value


# LLM: 纯函数；步骤类型只按 mode 决定，条件分支与通知有自己的节点类型。
# 函数用途: 返回步骤节点的 (类型, 键前缀)。
def _step_kind(mode):
    if mode in _CONDITION_MODES:
        return 'condition', 'cond'
    if mode == 'notification':
        return 'notification', 'notify'
    return 'step', 'step'


# LLM: 纯函数；显式下一跳、画布连线、depends_on 三者取并集，都没有时按步骤顺序串起来（与引擎默认顺序一致）。
# 函数用途: 计算一个工作流内部的步骤连线 [(from_step, to_step, 画布标签)]。
def _step_links(steps, canvas):
    ids = [step['step_id'] for step in steps]
    known = set(ids)
    links, seen = [], set()
    labels = {}
    for edge in canvas:
        if isinstance(edge, dict) and edge.get('from_step_id') in known and edge.get('to_step_id') in known:
            labels.setdefault((edge['from_step_id'], edge['to_step_id']), _line(edge.get('label')))

    def add(source, target):
        if source in known and target in known and (source, target) not in seen:
            seen.add((source, target))
            links.append((source, target))

    for step in steps:
        for target in step.get('next_step_ids') or ():
            add(step['step_id'], target)
    for source, target in labels:
        add(source, target)
    for step in steps:
        for dependency in step.get('depends_on') or ():
            add(dependency, step['step_id'])
    if not links:
        for source, target in zip(ids, ids[1:]):
            add(source, target)
    return [(source, target, labels.get((source, target), '')) for source, target in links]


# LLM: 纯函数；没有入边的步骤是入口（保持定义顺序）；全部成环时退回第一步。
# 函数用途: 返回工作流的入口步骤编号列表。
def _entry_steps(steps, links):
    targets = {target for _source, target, _label in links}
    entries = [step['step_id'] for step in steps if step['step_id'] not in targets]
    return entries or [step['step_id'] for step in steps[:1]]


# LLM: 每个工作流在一张图里只展开一次（不同父步骤复用同一份展开）；祖先链上出现自己即成环，不再展开；
#   超过深度上限也不展开。返回入口节点键，没有展开时返回 None。
# 函数用途: 展开一个工作流的步骤、分支、子工作流与声明引用。
def _expand_workflow(builder, workflow_id, *, depth, ancestors):
    if workflow_id in builder.expanded:
        return builder.expanded[workflow_id]
    row = builder.loader.workflow(workflow_id)
    if row is None:
        return None
    group = builder.group('workflow', row)
    steps = [{**step, 'subworkflow_ref': _workflow_ref(step.get('subworkflow_ref'))}
             for step in row.get('steps') or () if isinstance(step, dict) and step.get('step_id')]
    keys = {}
    for step in steps:
        node_type, prefix = _step_kind(step.get('mode'))
        key = f"{prefix}:{workflow_id}/{step['step_id']}"
        asset = None
        if step.get('script_id'):
            asset = ('script', step['script_id'])
        elif step.get('skill_ids'):
            asset = ('skill', step['skill_ids'][0])
        elif step.get('subworkflow_ref'):
            asset = ('workflow', step['subworkflow_ref'])
        reference = None
        if asset is not None:
            found = builder.asset(*asset)
            reference = {'kind': asset[0], 'id': asset[1], 'version': str((found or {}).get('version') or '')}
        position = step.get('ui_position') if isinstance(step.get('ui_position'), dict) and step.get('ui_position') else None
        text = step.get('description') if isinstance(step.get('description'), str) else ''
        if builder.node(key, node_type=node_type, mode=step.get('mode') or '', group=group,
                        label=_line(step.get('name') or step['step_id']),
                        description=text[:FLOW_DESCRIPTION_PREVIEW_SIZE] or None, asset=reference, ui_position=position):
            keys[step['step_id']] = key
    links = _step_links(steps, row.get('edges') or ())
    entries = [keys[step_id] for step_id in _entry_steps(steps, links) if step_id in keys]
    builder.expanded[workflow_id] = entries or None
    by_id = {step['step_id']: step for step in steps}
    for source, target, canvas_label in links:
        if source not in keys or target not in keys:
            continue
        if by_id[source].get('mode') in _CONDITION_MODES:
            label = canvas_label or condition_label(by_id[target].get('condition'))
            builder.edge(keys[source], keys[target], 'branch', label=label)
        else:
            builder.edge(keys[source], keys[target], 'next', label=canvas_label)
    for step in steps:
        if step['step_id'] not in keys:
            continue
        key = keys[step['step_id']]
        if step.get('script_id'):
            builder.declared.add(('script', step['script_id']))
            builder.edge(key, builder.asset_node('script', step['script_id']), 'uses', source='declared')
        for skill_id in step.get('skill_ids') or ():
            builder.declared.add(('skill', skill_id))
            builder.edge(key, builder.asset_node('skill', skill_id), 'uses', source='declared')
        if step.get('subworkflow_ref'):
            _link_subworkflow(builder, key, step['subworkflow_ref'], depth=depth, ancestors=ancestors | {workflow_id})
    _description_warnings(builder, group, row.get('description'), [
        ('script', step.get('script_id')) for step in steps] + [
        ('skill', skill_id) for step in steps for skill_id in step.get('skill_ids') or ()] + [
        ('workflow', step.get('subworkflow_ref')) for step in steps])
    return builder.expanded[workflow_id]


# LLM: 能展开就连到子工作流入口（subworkflow 边）；成环、超深、关闭展开或找不到时连到工作流资产节点。
# 函数用途: 处理一个子工作流步骤。
def _link_subworkflow(builder, step_key, workflow_id, *, depth, ancestors):
    builder.declared.add(('workflow', workflow_id))
    if builder.expand and workflow_id not in ancestors and depth + 1 <= FLOW_SUBWORKFLOW_DEPTH_COUNT:
        entries = _expand_workflow(builder, workflow_id, depth=depth + 1, ancestors=ancestors)
        if entries:
            for entry in entries:
                builder.edge(step_key, entry, 'subworkflow')
            return
    if builder.expand and workflow_id in ancestors:
        builder.warnings.append({'code': 'SUBWORKFLOW_CYCLE', 'kind': 'workflow', 'id': workflow_id,
                                 'detail': f'子工作流 {workflow_id} 成环，未再展开'})
    elif builder.expand and depth + 1 > FLOW_SUBWORKFLOW_DEPTH_COUNT:
        builder.warnings.append({'code': 'SUBWORKFLOW_DEPTH_LIMIT', 'kind': 'workflow', 'id': workflow_id,
                                 'detail': f'子工作流超过 {FLOW_SUBWORKFLOW_DEPTH_COUNT} 层，未再展开'})
    builder.edge(step_key, builder.asset_node('workflow', workflow_id), 'subworkflow')


# LLM: R4 只做 W0 子串提示，连线仍只认结构化 ID；同一组同一资产只提示一次。
# 函数用途: 生成 DESCRIPTION_REF_MISSING 提示。
def _description_warnings(builder, group, text, referenced):
    if not isinstance(text, str) or not text.strip():
        return
    if builder.catalog is None:
        builder.catalog = list(builder.loader.catalog() or ())
    refs = [(kind, asset_id) for kind, asset_id in referenced if asset_id]
    for item in mentioned_but_unreferenced(text, builder.catalog, refs):
        builder.warnings.append({'code': 'DESCRIPTION_REF_MISSING', 'group': group, 'kind': item['kind'],
                                 'id': item['id'], 'detail': f"描述提到 {item['kind']}:{item['id']}，但引用里没有"})


# LLM: 监控每条规则一个触发节点；执行目标是工作流时连到其入口步骤，脚本目标、规则/监控 uses 与监控其它结构化引用
#   画成声明的 uses 边；通知方式不是 none 时加一个通知节点。
# 函数用途: 以监控为起点画流程图。
def _monitor_flow(builder, job_id):
    monitor = builder.loader.monitor(job_id)
    if monitor is None:
        raise AssetFlowError('ASSET_NOT_FOUND', f'当前 owner 没有监控 {job_id}')
    group = builder.group('monitor', monitor)
    triggers = []
    for rule in monitor.get('rules') or ():
        rule_id = str(rule.get('id') or '')
        key = f'trigger:{job_id}/{rule_id}' if rule_id else f'trigger:{job_id}'
        label = ' · '.join(filter(None, (_line(rule.get('name')), _line(rule.get('schedule_text')))))
        if builder.node(key, node_type='trigger', group=group, label=label or rule_id or _line(monitor.get('name')),
                        rule_id=rule_id, use_llm=bool(rule.get('use_llm'))):
            triggers.append((rule_id, key, rule))
    targets = {(rule['target']['kind'], rule['target']['id']) for _rule_id, _key, rule in triggers
               if isinstance(rule.get('target'), dict) and rule['target'].get('kind') in ('workflow', 'script')}
    monitor_refs = [(item['kind'], item['id']) for item in monitor.get('uses') or ()]
    refs = monitor.get('refs') if isinstance(monitor.get('refs'), dict) else {}
    monitor_refs += [(kind[:-1], asset_id) for kind in ('workflows', 'scripts', 'skills') for asset_id in refs.get(kind) or ()
                     if (kind[:-1], asset_id) not in targets]
    for rule_id, key, rule in triggers:
        target = rule.get('target') if isinstance(rule.get('target'), dict) else None
        targeted = set()
        if target and target.get('kind') == 'workflow':
            builder.monitor_declared.add(('workflow', target['id']))
            builder.declared.add(('workflow', target['id']))
            targeted.add(('workflow', target['id']))
            entries = _expand_workflow(builder, target['id'], depth=0, ancestors=frozenset())
            if entries:
                for entry in entries:
                    builder.edge(key, entry, 'next')
            else:
                builder.edge(key, builder.asset_node('workflow', target['id']), 'next')
        elif target and target.get('kind') == 'script':
            builder.monitor_declared.add(('script', target['id']))
            builder.declared.add(('script', target['id']))
            targeted.add(('script', target['id']))
            builder.edge(key, builder.asset_node('script', target['id']), 'uses', source='declared')
        rule_uses = [(item['kind'], item['id']) for item in rule.get('uses') or ()]
        for kind, asset_id in dict.fromkeys(rule_uses + monitor_refs):
            if (kind, asset_id) in targeted:
                continue
            builder.monitor_declared.add((kind, asset_id))
            builder.declared.add((kind, asset_id))
            builder.edge(key, builder.asset_node(kind, asset_id), 'uses', source='declared')
        mode = rule.get('delivery_mode')
        if mode and mode != 'none':
            notify = f'notify:{job_id}/{rule_id}' if rule_id else f'notify:{job_id}'
            if builder.node(notify, node_type='notification', group=group, label=_line(f'通知：{mode}'), delivery_mode=mode):
                builder.edge(key, notify, 'next')
    if builder.include_observed:
        _observed(builder, job_id, triggers)
    _description_warnings(builder, group, monitor.get('description'), sorted(builder.monitor_declared))


# LLM: 只画已登记资产（未登记指纹是候选素材，不进图）；规则找不到时挂到第一条触发并在边上标规则编号。
#   DECLARED_NOT_OBSERVED 只核监控级声明（uses、执行目标与其它结构化引用）：S3 不按步骤记录引擎内的调用。
# 函数用途: 加入近期实际调用的 observed 边并生成两类观察提示。
def _observed(builder, job_id, triggers):
    rows = builder.loader.observed(job_id, builder.window_days) or ()
    by_rule = {rule_id: key for rule_id, key, _rule in triggers}
    first = triggers[0][1] if triggers else None
    observed = {}
    for row in rows:
        kind, asset_id = row.get('kind'), row.get('id')
        if kind not in ('script', 'workflow', 'skill') or not asset_id:
            continue
        total = observed.setdefault((kind, asset_id), [0, 0])
        total[0] += int(row.get('count') or 0)
        total[1] += int(row.get('rounds') or 0)
        source = by_rule.get(str(row.get('rule_id') or ''), first)
        if source is None or kind == 'workflow' and builder.expanded.get(asset_id):
            # 已展开的工作流本身就是图里的步骤，只计入提示，不再另画资产节点。
            continue
        builder.edge(source, builder.asset_node(kind, asset_id), 'uses', source='observed',
                     count=int(row.get('count') or 0), rounds=int(row.get('rounds') or 0),
                     rule_id=str(row.get('rule_id') or ''))
    for kind, asset_id in sorted(builder.monitor_declared):
        if (kind, asset_id) not in observed:
            builder.warnings.append({'code': 'DECLARED_NOT_OBSERVED', 'kind': kind, 'id': asset_id,
                                     'detail': f'声明引用了 {kind}:{asset_id}，但近 {builder.window_days} 天一次都没有调用'})
    for (kind, asset_id), (count, rounds) in sorted(observed.items()):
        if (kind, asset_id) not in builder.declared:
            builder.warnings.append({'code': 'OBSERVED_NOT_DECLARED', 'kind': kind, 'id': asset_id, 'count': count,
                                     'rounds': rounds, 'detail': f'近 {builder.window_days} 天实际调用了 {kind}:{asset_id}，但没有声明'})


# LLM: 只用于字节预算估算，与宿主规范 JSON 同为紧凑 UTF-8。
# 函数用途: 返回一个值序列化后的字节数（含分隔符）。
def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) + 1


# LLM: 按节点、再按连线的构建顺序贪心保留，节点最多用预算的 2/5，其余给连线；连线两端都必须保留。
# 函数用途: 在字节预算内裁剪流程图，返回保留的节点、连线与被裁掉的节点数、连线数。
def _fit_bytes(nodes, edges, budget):
    size = _size
    used, kept = 0, []
    for node in nodes:
        used += size(node)
        if used > budget * 2 // 5:
            break
        kept.append(node)
    names = {node['key'] for node in kept}
    selected = []
    for edge in edges:
        if edge['from'] in names and edge['to'] in names:
            used += size(edge)
            if used > budget:
                break
            selected.append(edge)
    dropped_edges = sum(1 for edge in edges if edge['from'] in names and edge['to'] in names) - len(selected)
    return kept, selected, len(nodes) - len(kept), dropped_edges


# LLM: 起点只能是监控或工作流；加载器的读失败按原异常上抛，由调用方映射；结果顺序只取决于输入，重复调用结果相同。
# 函数用途: 构建 assets.flow 的返回体 {root, groups, nodes, edges, warnings, truncated}。
def build_asset_flow(root_kind, root_id, loader, *, observed_window_days=3, expand_subworkflows=True,
                     include_observed=True, max_bytes=None) -> dict:
    if root_kind not in FLOW_ROOT_KINDS:
        raise AssetFlowError('FLOW_ROOT_UNSUPPORTED', '流程图起点只能是 monitor 或 workflow')
    builder = _FlowBuilder(loader, window_days=observed_window_days, expand_subworkflows=expand_subworkflows,
                           include_observed=include_observed)
    if root_kind == 'monitor':
        _monitor_flow(builder, root_id)
    elif _expand_workflow(builder, root_id, depth=0, ancestors=frozenset()) is None and root_id not in builder.expanded:
        raise AssetFlowError('ASSET_NOT_FOUND', f'当前 owner 没有工作流 {root_id}')
    nodes, edges = list(builder.nodes.values()), list(builder.edges.values())
    dropped_nodes, dropped_edges = builder.truncated['nodes'], builder.truncated['edges']
    if max_bytes is not None:
        budget = max_bytes - _size(list(builder.groups.values())) - _size(builder.warnings) - 1024
        nodes, edges, extra_nodes, extra_edges = _fit_bytes(nodes, edges, budget)
        dropped_nodes, dropped_edges = dropped_nodes + extra_nodes, dropped_edges + extra_edges
    warnings = list(builder.warnings)
    if dropped_nodes or dropped_edges:
        warnings.append({'code': 'FLOW_TRUNCATED', 'dropped_nodes': dropped_nodes, 'dropped_edges': dropped_edges,
                         'detail': f'流程图过大，已省略 {dropped_nodes} 个节点、{dropped_edges} 条连线'})
    root_group = next(iter(builder.groups), '')
    return {'root': f'{root_kind}:{root_id}', 'root_group': root_group, 'groups': list(builder.groups.values()),
            'nodes': nodes, 'edges': edges, 'warnings': warnings, 'truncated': bool(dropped_nodes or dropped_edges)}
