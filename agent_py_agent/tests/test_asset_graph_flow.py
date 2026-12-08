"""assets.flow 流程图：job50 形状的监控、分支工作流、子工作流、成环、超深、截断与确定性。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.asset_flow import (
    FLOW_MAX_EDGES_COUNT,
    FLOW_MAX_NODES_COUNT,
    AssetFlowError,
    build_asset_flow,
    condition_label,
)


# LLM: 内存加载器，形状与插件宿主 _FlowLoader 相同；记录每类读取次数，核对同一资产只读一次。
# 类用途: 为流程图构建提供测试资产。
class _Loader:
    def __init__(self, monitors=(), workflows=(), assets=(), observed=()):
        self.monitors = {row['id']: row for row in monitors}
        self.workflows = {row['id']: row for row in workflows}
        self.assets = {(row['kind'], row['id']): row for row in assets}
        self.rows = list(observed)
        self.calls = {'monitor': 0, 'workflow': 0, 'asset': 0, 'observed': 0, 'catalog': 0}

    def monitor(self, job_id):
        self.calls['monitor'] += 1
        return self.monitors.get(job_id)

    def workflow(self, workflow_id):
        self.calls['workflow'] += 1
        return self.workflows.get(workflow_id)

    def asset(self, kind, asset_id):
        self.calls['asset'] += 1
        if kind == 'workflow' and asset_id in self.workflows:
            row = self.workflows[asset_id]
            return {'kind': kind, 'id': asset_id, 'name': row['name'], 'version': row['version'], 'description': ''}
        return self.assets.get((kind, asset_id))

    def observed(self, job_id, window_days):
        self.calls['observed'] += 1
        return self.rows

    def catalog(self):
        self.calls['catalog'] += 1
        return [(kind, asset_id, row['name']) for (kind, asset_id), row in self.assets.items()] + [
            ('workflow', row['id'], row['name']) for row in self.workflows.values()] + [('script', 'ip_lookup', 'IP 查询')]


def _step(step_id, mode='deterministic_script', **fields):
    return {'step_id': step_id, 'name': step_id, 'mode': mode, **fields}


# LLM: 与线上 job50 同形：两条规则（工作流巡检 + 早报脚本）、监控级 uses、分支工作流内含子工作流与通知步骤。
# 函数用途: 构造 job50 形状的测试资产。
def _job50(observed=()):
    monitor = {'id': 'job_50', 'name': '20 分钟巡检', 'alias': 'job50', 'version': '12', 'status': 'active',
               'description': '每 20 分钟一轮：跑 run_round，退出码 10 时用 judge 判定；必要时调用 ip_lookup。',
               'rules': [{'id': 'rule1', 'name': '巡检', 'schedule_text': '每 20 分钟', 'use_llm': True,
                          'target': {'kind': 'workflow', 'id': 'round_flow', 'version': None},
                          'uses': [{'kind': 'skill', 'id': 'judge_rules'}], 'delivery_mode': 'origin'},
                         {'id': 'rule2', 'name': '早报', 'schedule_text': 'cron 0 9 * * *', 'use_llm': False,
                          'target': {'kind': 'script', 'id': 'morning_report', 'version': None}, 'uses': [],
                          'delivery_mode': 'none'}],
               'uses': [{'kind': 'script', 'id': 'sum_bundle'}],
               'refs': {'workflows': ['round_flow'], 'scripts': ['morning_report', 'sum_bundle'], 'skills': ['judge_rules']}}
    round_flow = {'id': 'round_flow', 'name': '巡检流程', 'version': '3', 'description': '先跑一轮，再按退出码分支。',
                  'steps': [_step('run', script_id='run_round', next_step_ids=['exit']),
                            _step('exit', 'condition_branch', next_step_ids=['judge', 'log', 'archive']),
                            _step('judge', 'llm_skill_analysis', skill_ids=['judge_rules'],
                                  condition={'op': 'eq', 'ref': {'step_id': 'run', 'key': 'exit_code'}, 'value': 10}, next_step_ids=['notify']),
                            _step('log', script_id='write_log', condition={'op': 'eq', 'ref': {'step_id': 'run', 'key': 'exit_code'}, 'value': 0}),
                            _step('archive', 'subworkflow', subworkflow_ref='workflow:archive_flow'),
                            _step('notify', 'notification')],
                  'edges': [{'from_step_id': 'exit', 'to_step_id': 'log', 'label': '正常'}]}
    archive = {'id': 'archive_flow', 'name': '归档', 'version': '1', 'description': '',
               'steps': [_step('pack', script_id='pack_files')], 'edges': []}
    assets = [{'kind': 'script', 'id': name, 'name': name, 'version': '2', 'description': f'{name} 说明'}
              for name in ('run_round', 'write_log', 'pack_files', 'morning_report', 'sum_bundle', 'tmp_probe')]
    assets.append({'kind': 'skill', 'id': 'judge_rules', 'name': '判定口径', 'version': '4', 'description': ''})
    return _Loader([monitor], [round_flow, archive], assets, observed)


def _keys(rows):
    return [row['key'] for row in rows]


def test_job50_flow_has_triggers_branches_subworkflow_assets_and_all_warnings():
    observed = [{'kind': 'script', 'id': 'run_round', 'rule_id': 'rule1', 'count': 69, 'rounds': 69},
                {'kind': 'script', 'id': 'sum_bundle', 'rule_id': 'rule1', 'count': 12, 'rounds': 6},
                {'kind': 'script', 'id': 'tmp_probe', 'rule_id': 'rule1', 'count': 4, 'rounds': 2},
                {'kind': 'script', 'id': '', 'fingerprint': 'sha256:abc', 'rule_id': 'rule1', 'count': 9, 'rounds': 3},
                {'kind': 'workflow', 'id': 'round_flow', 'rule_id': 'rule1', 'count': 72, 'rounds': 72}]
    loader = _job50(observed)
    flow = build_asset_flow('monitor', 'job_50', loader, observed_window_days=3)
    nodes = {row['key']: row for row in flow['nodes']}
    assert flow['root'] == 'monitor:job_50' and flow['root_group'] == 'monitor:job_50@12'
    assert {row['key'] for row in flow['groups']} >= {'monitor:job_50@12', 'workflow:round_flow@3', 'workflow:archive_flow@1',
                                                       'script:run_round@2', 'skill:judge_rules@4'}
    assert nodes['trigger:job_50/rule1']['type'] == 'trigger' and nodes['trigger:job_50/rule1']['use_llm'] is True
    assert nodes['cond:round_flow/exit']['type'] == 'condition'
    assert nodes['notify:round_flow/notify']['type'] == 'notification'
    assert nodes['notify:job_50/rule1']['type'] == 'notification' and 'notify:job_50/rule2' not in nodes
    assert nodes['step:archive_flow/pack']['group'] == 'workflow:archive_flow@1'
    edges = {(row['from'], row['to'], row['kind'], row.get('source', '')): row for row in flow['edges']}
    assert ('trigger:job_50/rule1', 'step:round_flow/run', 'next', '') in edges
    assert edges[('cond:round_flow/exit', 'step:round_flow/judge', 'branch', '')]['label'] == 'run.exit_code = 10'
    assert edges[('cond:round_flow/exit', 'step:round_flow/log', 'branch', '')]['label'] == '正常'
    assert ('step:round_flow/archive', 'step:archive_flow/pack', 'subworkflow', '') in edges
    assert ('step:round_flow/judge', 'skill:judge_rules@4', 'uses', 'declared') in edges
    assert ('trigger:job_50/rule2', 'script:morning_report@2', 'uses', 'declared') in edges
    observed_edge = edges[('trigger:job_50/rule1', 'script:run_round@2', 'uses', 'observed')]
    assert observed_edge['count'] == 69 and observed_edge['rounds'] == 69
    assert not any(row['to'] == 'workflow:round_flow@3' for row in flow['edges'])
    warnings = {(row['code'], row.get('id')) for row in flow['warnings']}
    assert ('OBSERVED_NOT_DECLARED', 'tmp_probe') in warnings
    assert ('DECLARED_NOT_OBSERVED', 'judge_rules') in warnings and ('DECLARED_NOT_OBSERVED', 'morning_report') in warnings
    assert ('DECLARED_NOT_OBSERVED', 'sum_bundle') not in warnings and ('OBSERVED_NOT_DECLARED', 'run_round') not in warnings
    assert ('DESCRIPTION_REF_MISSING', 'ip_lookup') in warnings
    assert flow['truncated'] is False
    assert loader.calls['workflow'] == 2 and loader.calls['catalog'] == 1
    assert json.dumps(build_asset_flow('monitor', 'job_50', _job50(observed)), sort_keys=True) == json.dumps(flow, sort_keys=True)


def test_flow_without_observed_or_expansion_and_workflow_root():
    flow = build_asset_flow('monitor', 'job_50', _job50(), include_observed=False, expand_subworkflows=False)
    assert not any(row.get('source') == 'observed' for row in flow['edges'])
    assert not any(row['code'] in ('DECLARED_NOT_OBSERVED', 'OBSERVED_NOT_DECLARED') for row in flow['warnings'])
    assert ('step:round_flow/archive', 'workflow:archive_flow@1', 'subworkflow') in {
        (row['from'], row['to'], row['kind']) for row in flow['edges']}
    root = build_asset_flow('workflow', 'archive_flow', _job50())
    assert root['root_group'] == 'workflow:archive_flow@1' and _keys(root['nodes'])[0] == 'step:archive_flow/pack'
    with pytest.raises(AssetFlowError) as missing:
        build_asset_flow('workflow', 'nope', _job50())
    assert missing.value.code == 'ASSET_NOT_FOUND'
    with pytest.raises(AssetFlowError) as unsupported:
        build_asset_flow('script', 'run_round', _job50())
    assert unsupported.value.code == 'FLOW_ROOT_UNSUPPORTED'


def test_cyclic_subworkflow_and_depth_limit_terminate_with_warnings():
    cyclic = _Loader(workflows=[
        {'id': 'a', 'name': 'A', 'version': '1', 'steps': [_step('call_b', 'subworkflow', subworkflow_ref='b')], 'edges': []},
        {'id': 'b', 'name': 'B', 'version': '1', 'steps': [_step('call_a', 'subworkflow', subworkflow_ref='a')], 'edges': []}])
    flow = build_asset_flow('workflow', 'a', cyclic)
    assert [row['code'] for row in flow['warnings']] == ['SUBWORKFLOW_CYCLE']
    assert ('step:b/call_a', 'workflow:a@1', 'subworkflow') in {(row['from'], row['to'], row['kind']) for row in flow['edges']}
    chain = [{'id': f'w{index}', 'name': f'W{index}', 'version': '1', 'edges': [],
              'steps': [_step('next', 'subworkflow', subworkflow_ref=f'w{index + 1}')] if index < 8 else [_step('leaf')]}
             for index in range(9)]
    deep = build_asset_flow('workflow', 'w0', _Loader(workflows=chain))
    assert [row['code'] for row in deep['warnings']] == ['SUBWORKFLOW_DEPTH_LIMIT']
    assert {row['group'] for row in deep['nodes'] if row['type'] == 'step'} == {f'workflow:w{index}@1' for index in range(6)}


def test_flow_truncates_at_hard_bounds_and_byte_budget():
    steps = [_step(f's{index:04d}', script_id=f'script{index % 40}', next_step_ids=[f's{index + 1:04d}', f's{index + 2:04d}'][
        :max(0, min(2, 699 - index))]) for index in range(700)]
    big = _Loader(workflows=[{'id': 'big', 'name': 'Big', 'version': '1', 'steps': steps, 'edges': []}],
                  assets=[{'kind': 'script', 'id': f'script{index}', 'name': f's{index}', 'version': '1'} for index in range(40)])
    flow = build_asset_flow('workflow', 'big', big)
    assert len(flow['nodes']) == FLOW_MAX_NODES_COUNT and len(flow['edges']) <= FLOW_MAX_EDGES_COUNT
    assert flow['truncated'] is True and flow['warnings'][-1]['code'] == 'FLOW_TRUNCATED'
    small = build_asset_flow('workflow', 'big', big, max_bytes=20_000)
    assert len(json.dumps(small, ensure_ascii=False).encode()) < 20_000 and small['truncated'] is True
    names = {row['key'] for row in small['nodes']}
    assert all(row['from'] in names and row['to'] in names for row in small['edges'])


def test_condition_labels_are_structural_only():
    both = {'op': 'and', 'conditions': [{'op': 'gte', 'ref': {'step_id': 's', 'key': 'score'}, 'value': 3},
                                        {'op': 'in', 'ref': {'step_id': 's', 'key': 'tier'}, 'value': ['a', 'b']}]}
    assert condition_label(both) == 's.score ≥ 3 且 s.tier ∈ ["a", "b"]'
    assert condition_label({'op': 'lt', 'ref': {'step_id': 's', 'key': 'x'}, 'value': 1}) == 's.x < 1'
    assert condition_label({'op': 'exists', 'ref': {'step_id': 's', 'key': 'x'}}) == 's.x 存在'
    assert condition_label(None) == '' and condition_label('  exit  code ') == 'exit code'
