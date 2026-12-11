"""S2：/workflow、/script、/skill 只读查看在 TUI（经 Gateway 与直连）和飞书群 owner 上的一致性。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.asset_view_control import (
    asset_view_usage,
    execute_asset_view_direct,
    render_asset_detail,
    render_asset_list,
)
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    execute_gateway_conversation_control,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

_DESCRIPTOR = {'name': '汇总', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
               'io_contract': {'inputs': [], 'outputs': ['result']}}


# LLM: 真实 SimpleAgent（echo 后端，不调模型）；TUI 用本机主 owner，飞书用群 owner，共用同一 home 根。
# 函数用途: 构造指定 owner 的 agent。
def _agent(tmp_path, group=''):
    return SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'),
                                   my_agent_owner_provider='feishu' if group else 'local',
                                   my_agent_owner_kind='group' if group else 'main',
                                   my_agent_owner_id=group or 'main', enable_plugins=False), tmp_path)


# LLM: 资产全部经真实工具/Store 写入当前 owner 根；prefix 区分两个 owner 的资产 ID。
# 函数用途: 为一个 owner 准备脚本、两个工作流（一个无描述）、一个自建 skill、一个监控。
def _seed(agent, prefix):
    home = agent.home_paths.owner_home_dir
    script = ScriptsTool(home).execute({'action': 'register', 'effects': 'external', 'script_id': f'{prefix}sum', 'code': 'print(1)\n',
                                        'descriptor': _DESCRIPTOR, 'description': '汇总脚本：输出 result'})
    assert script.ok, script.output
    definition = {'descriptor': {'name': '巡检', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
                                 'io_contract': {}},
                  'steps': [{'step_id': 'a', 'name': '跑脚本', 'mode': 'deterministic_script',
                             'script_id': f'{prefix}sum'}]}
    saved = WorkflowsTool(home).execute({'action': 'save', 'workflow_id': f'{prefix}wf', 'definition': definition,
                                         'description': '巡检流程：每天汇总一次'})
    assert saved.ok, saved.output
    plain = {**definition, 'descriptor': {**definition['descriptor'], 'id': f'{prefix}plain', 'kind': 'workflow',
                                          'name': '旧流程'}}
    WorkflowStore(home).save_workflow(plain)
    skill = home / 'skills' / f'{prefix}demo'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text(f'---\nname: {prefix}demo\ndescription: 演示技能\n---\n正文\n')
    job = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name='巡检监控', prompt='synthetic', thread_id='source',
        schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'},
        creator={'channel': 'feishu', 'actor_id': 'ou_a'}, now=1000,
        execution_target={'kind': 'workflow', 'asset_id': f'{prefix}wf', 'pinned_version': 1}))[0]
    return job['job_id']


# LLM: 两个 owner 同一 home 根：本机主 owner 走 TUI 通道，飞书群 owner 走 feishu 通道。
# 函数用途: 返回 (agent, scope, prefix) 两组参数。
@pytest.fixture
def owners(tmp_path):
    main, group = _agent(tmp_path), _agent(tmp_path, group='oc_s2')
    builtin = tmp_path / 'home' / 'shared' / 'builtin' / 'bdemo'
    builtin.mkdir(parents=True)
    (builtin / 'SKILL.md').write_text('---\nname: bdemo\ndescription: 内置演示\n---\n正文\n')
    monitors = {'tui': _seed(main, 'm'), 'feishu': _seed(group, 'g')}
    return {
        'tui': (main, GatewayControlScope('local-agent', 'tui', 'c1', resolved_owner=OwnerIdentity.local_main()),
                'm', monitors['tui']),
        'feishu': (group, GatewayControlScope('ou_a', 'feishu', 'oc_s2',
                                              resolved_owner=OwnerIdentity.provider_group('feishu', 'oc_s2')),
                   'g', monitors['feishu']),
    }


# LLM: 经完整 Gateway 控制入口（含命令目录鉴权与 owner 解析）执行。
# 函数用途: 执行一条查看命令。
def _run(agent, scope, text):
    return execute_gateway_conversation_control(agent, gateway_paths(agent), parse_conversation_control(text), scope)


# LLM: 列表、详情、无描述、缺失 ID 在两个通道逐项一致，只有空间标签不同。
# 函数用途: 验证三类查看命令的列表与详情。
@pytest.mark.parametrize('surface', ['tui', 'feishu'])
def test_views_list_and_detail_on_both_surfaces(owners, surface):
    agent, scope, p, monitor = owners[surface]
    listing = _run(agent, scope, '/workflow')
    assert listing.ok and listing.details == {'total': 2, 'load_error_codes': []}
    assert f'巡检（{p}wf） v1 启用 被1个监控使用 最近运行 未运行' in listing.message
    assert f'旧流程（{p}plain） v1 启用 被0个监控使用 最近运行 未运行' in listing.message
    detail = _run(agent, scope, f'/workflow {p}wf')
    assert detail.ok
    assert '描述：巡检流程：每天汇总一次' in detail.message
    assert '描述版本 r1' in detail.message and '作者 agent' in detail.message and '来源 agent' in detail.message
    assert f'监控 巡检监控（{monitor}）' in detail.message and '运行摘要：共 0 次' in detail.message
    assert f'引用：脚本 {p}sum' in detail.message
    assert '描述：暂无描述' in _run(agent, scope, f'/workflow workflow:{p}plain').message
    scripts = _run(agent, scope, '/script')
    assert f'汇总（{p}sum） v1 运行0次 最近状态 未运行 被2处引用' in scripts.message
    script = _run(agent, scope, f'/script {p}sum')
    assert '描述：汇总脚本：输出 result' in script.message and f'工作流 巡检（{p}wf）' in script.message
    assert '近 30 天：运行 0 次（其中指纹命中 0 次） · 涉及监控 0 个' in script.message
    skills = _run(agent, scope, '/skill')
    assert f'{p}demo（{p}demo） v1.0.0 自建 主动使用 0 涉及任务 0' in skills.message
    assert 'bdemo（bdemo） v1.0.0 内置' in skills.message
    skill = _run(agent, scope, f'/skill {p}demo')
    assert '描述：演示技能' in skill.message and '来自 SKILL.md' in skill.message
    missing = _run(agent, scope, '/workflow absent')
    assert not missing.ok and missing.error_code == 'ASSET_NOT_FOUND'
    usage = _run(agent, scope, '/script a b')
    assert not usage.ok and usage.error_code == 'ASSET_VIEW_USAGE'


# LLM: 两个 owner 互相看不到对方的资产；/skills 仍走原学习候选命令。
# 函数用途: 验证 owner 隔离与 /skills 不变。
def test_other_owner_assets_are_invisible_and_skills_unchanged(owners):
    main, tui_scope, _, _ = owners['tui']
    group, feishu_scope, _, _ = owners['feishu']
    assert _run(group, feishu_scope, '/workflow mwf').error_code == 'ASSET_NOT_FOUND'
    assert _run(main, tui_scope, '/script gsum').error_code == 'ASSET_NOT_FOUND'
    assert 'gwf' not in _run(main, tui_scope, '/workflow').message
    assert 'mdemo' not in _run(group, feishu_scope, '/skill').message
    assert parse_conversation_control('/skills').kind == 'skills'
    assert parse_conversation_control('/skill').kind == 'skill'


# LLM: TUI 直连（不经 Gateway）与经 Gateway 的 TUI 输出同一正文。
# 函数用途: 验证直连入口一致。
def test_direct_tui_matches_gateway_tui(owners):
    agent, scope, p, _ = owners['tui']
    for text in ('/workflow', f'/workflow {p}wf', '/script', '/skill', f'/skill {p}demo'):
        direct = execute_asset_view_direct(agent, parse_conversation_control(text), usage_provider=asset_view_usage)
        through = _run(agent, scope, text)
        assert direct.ok and through.ok
        assert direct.message.split('\n', 1)[1] == through.message.split('\n', 1)[1]


# LLM: 渲染是纯函数：飞书列表最多 50 行并提示详情命令，超长描述截断；usage 钩子给出时显示统计。
# 函数用途: 验证飞书长度收口与 usage 渲染。
def test_render_im_limits_and_usage_hook():
    rows = [{'kind': 'skill', 'id': f's{index:03d}', 'name': f'技能{index}', 'version': '1.0.0', 'enabled': True,
             'source': 'learned', 'used_by': [], 'refs': {}, 'runtime_summary': {}} for index in range(60)]
    im = render_asset_list('skill', rows, surface='im', usage={'s000': {'active_uses': 7, 'task_count': 3}})
    assert im.count('\n') == 51 and '另有 10 个未显示' in im
    assert '技能0（s000） v1.0.0 学习 主动使用 7 涉及任务 3' in im
    assert render_asset_list('skill', rows, surface='local').count('\n') == 61
    item = {**rows[0], 'description': '长' * 4000, 'description_revision': 2, 'description_updated_at': '',
            'description_updated_by': {'kind': 'user', 'display': '小叶'}, 'description_source': 'user',
            'description_origin': 'block', 'when_to_use': ''}
    detail = render_asset_detail('skill', item, surface='im', usage={'active_uses': 7, 'task_count': 3,
                                                                     'lifecycle': '已固定', 'quality': '好评 3'})
    assert '共 4000 字' in detail and '作者 小叶' in detail and '生命周期：已固定' in detail
    assert '近 30 天：主动使用 7 次 · 涉及任务 3 个' in detail and '质量：好评 3' in detail
    assert '长' * 4000 in render_asset_detail('skill', item, surface='local')


# LLM: 默认统计来源把 asset_usage 的字段换成视图字段：skill 取不同任务数、学习生命周期与效果，脚本取运行与指纹命中。
# 函数用途: 验证 usage 适配器的字段换算与脚本详情的运行统计行。
def test_usage_adapter_maps_asset_usage_shapes(monkeypatch):
    from agent_py_agent.agent.assets import asset_usage as usage_module

    replies = {
        'skill': {'kind': 'skill', 'id': 'k1', 'window_days': 30, 'carried_injections': 25, 'active_uses': 5,
                  'distinct_tasks': 2, 'helped': 3, 'hurt': 1,
                  'lifecycle': {'state': 'trial', 'quality': 'trial', 'uses_to_establish': 2}},
        'script': {'kind': 'script', 'id': 's1', 'window_days': 30, 'runs': 96, 'failures': 2, 'last_status': 'succeeded',
                   'by_monitor': [{'monitor': {'kind': 'monitor', 'id': 'job_a'}, 'runs': 72},
                                  {'monitor': {'kind': 'monitor', 'id': 'job_b'}, 'runs': 24}], 'fingerprint_hits': 90},
    }
    seen = []

    def fake(owner_home, kind, asset_id, *, window_days=7, now=None):
        seen.append((owner_home, kind, asset_id, window_days))
        return replies[kind]

    monkeypatch.setattr(usage_module, 'asset_usage', fake)
    skill = asset_view_usage('/h', 'skill', 'k1', 30)
    assert seen[-1] == ('/h', 'skill', 'k1', 30)
    assert skill == {'window_days': 30, 'active_uses': 5, 'task_count': 2, 'lifecycle': '试用（还差 2 次转正）',
                     'quality': '试用 · 有帮助 3 次 · 有妨碍 1 次 · 自动携带 25 次'}
    script = asset_view_usage('/h', 'script', 's1', 30)
    assert script == {'window_days': 30, 'runs': 96, 'fingerprint_hits': 90, 'monitor_count': 2}
    row = {'kind': 'script', 'id': 's1', 'name': '汇总', 'version': '1', 'enabled': True, 'scope_layer': 'owner',
           'used_by': [], 'refs': {}, 'runtime_summary': {'run_count': 6}, 'description': ''}
    detail = render_asset_detail('script', row, usage=script)
    assert '近 30 天：运行 96 次（其中指纹命中 90 次） · 涉及监控 2 个' in detail and '主动使用' not in detail


# LLM: 运行摘要来自 SQLite 聚合（含非阻塞记录），列表与详情都显示；两个通道一致。
# 函数用途: 验证运行次数与最近状态。
@pytest.mark.parametrize('surface', ['tui', 'feishu'])
def test_views_show_run_summaries(owners, surface):
    from agent_py_agent.agent.assets.script_store import ScriptStore

    agent, scope, p, _ = owners[surface]
    home = agent.home_paths.owner_home_dir
    ScriptStore(home).record_run_summary(f'{p}sum', 'failed', 5, blocking=True, last_error='boom')
    ScriptStore(home).record_run_summary(f'{p}sum', 'success', 5, blocking=False, run_id='second')
    WorkflowStore(home).record_run_summary(f'{p}wf', 'success', 7, blocking=True)
    assert f'汇总（{p}sum） v1 运行2次 最近状态 成功 被2处引用' in _run(agent, scope, '/script').message
    assert '运行摘要：共 1 次 · 最近' in _run(agent, scope, f'/workflow {p}wf').message
    assert '成功 · 连续失败 0 次' in _run(agent, scope, f'/workflow {p}wf').message


def _owner_agent_and_scope(tmp_path, surface_kind: str):
    if surface_kind == 'local_main':
        agent = SimpleAgent(AgentConfig(
            model_backend='echo', my_agent_home=str(tmp_path / 'home'),
            my_agent_owner_provider='local', my_agent_owner_kind='main',
            my_agent_owner_id='main', enable_plugins=False,
        ), tmp_path)
        scope = GatewayControlScope('local-agent', 'tui', 'tui-main', resolved_owner=OwnerIdentity.local_main())
        return agent, scope
    agent = SimpleAgent(AgentConfig(
        model_backend='echo', my_agent_home=str(tmp_path / 'home'),
        my_agent_owner_provider='feishu', my_agent_owner_kind='user',
        my_agent_owner_id='ou_synth_user', enable_plugins=False,
    ), tmp_path)
    scope = GatewayControlScope(
        'ou_synth_user', 'feishu', 'oc_p2p_synth',
        metadata={'channel_chat_type': 'p2p'},
        resolved_owner=OwnerIdentity('feishu', 'user', 'ou_synth_user'),
    )
    return agent, scope


@pytest.mark.parametrize('surface_kind', ['local_main', 'feishu_user'])
def test_workflow_detail_ordered_steps_branches_and_redaction(tmp_path, surface_kind):
    from agent_py_agent.agent.adapter.feishu_render import MAX_MESSAGE_CHARS
    from agent_py_agent.agent.assets.script_store import ScriptStore

    agent, scope = _owner_agent_and_scope(tmp_path, surface_kind)
    home = agent.home_paths.owner_home_dir
    secret = 'sk-live-' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6'

    s_res = ScriptsTool(home).execute({
        'action': 'register', 'effects': 'read_only', 'script_id': 'fetch_alerts',
        'code': 'print("{}")\n',
        'descriptor': {**_DESCRIPTOR, 'name': '拉取告警'},
        'description': '拉最近 2 分钟告警\n第二行内部说明 /Users/synth/private/fetch.py',
    })
    assert s_res.ok, s_res.output

    skill_dir = home / 'skills' / 'judge_rules'
    skill_dir.mkdir(parents=True)
    (skill_dir / 'SKILL.md').write_text('---\nname: 研判规则\ndescription: 按告警等级与白名单判定\n---\n正文\n')

    sub_def = {
        'descriptor': {'name': '通知值班', 'access_targets': [], 'data_sources': [], 'credential_refs': [], 'io_contract': {}},
        'steps': [{'step_id': 'post', 'name': '发送通知', 'mode': 'notification'}],
    }
    sub_saved = WorkflowsTool(home).execute({
        'action': 'save', 'workflow_id': 'notify_oncall', 'definition': sub_def,
        'description': '发飞书\n附带值班群回执',
    })
    assert sub_saved.ok, sub_saved.output

    main_def = {
        'descriptor': {'name': '告警处置流', 'access_targets': [], 'data_sources': [], 'credential_refs': [], 'io_contract': {}},
        'steps': [
            {'step_id': 'fetch', 'name': '取数', 'mode': 'deterministic_script', 'script_id': 'fetch_alerts'},
            {'step_id': 'judge', 'name': '研判', 'mode': 'llm_skill_analysis', 'skill_ids': ['judge_rules'],
             'condition': {'op': 'gt', 'ref': {'step_id': 'fetch', 'key': 'count'}, 'value': 0}},
            {'step_id': 'notify', 'name': '值班通知', 'mode': 'subworkflow', 'subworkflow_ref': 'notify_oncall'},
            {'step_id': 'archive', 'name': '写归档', 'mode': 'tool_call',
             'tool_spec': {'tool_name': 'read_file', 'arguments': {'path': 'summary.txt'}}},
        ],
        'edges': [
            {'from_step_id': 'judge', 'to_step_id': 'notify', 'label': '高危'},
            {'from_step_id': 'judge', 'to_step_id': 'archive', 'label': '低危'},
        ],
    }
    wf_desc = ('自动拉取并研判告警，高危通知值班。' + ('详' * 1800)
               + f' 路径 /Users/synth/secret/flow.yaml token={secret}')
    wf_saved = WorkflowsTool(home).execute({
        'action': 'save', 'workflow_id': 'alert_pipeline', 'definition': main_def, 'description': wf_desc,
    })
    assert wf_saved.ok, wf_saved.output

    WorkflowStore(home).record_run_summary(
        'alert_pipeline', 'failed', 12, blocking=True,
        last_error=f'{{"error": "connect /Users/synth/db/prod.sqlite failed", "token": "{secret}"}}',
    )
    job = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name='告警巡检监控', prompt='synthetic', thread_id='t-synth',
        schedule={'kind': 'every', 'every_seconds': 300, 'anchor_at': 1000, 'timezone': 'UTC'},
        creator={'channel': 'feishu', 'actor_id': 'ou_synth_user'} if surface_kind == 'feishu_user' else {'local': True},
        now=1000,
        execution_target={'kind': 'workflow', 'asset_id': 'alert_pipeline', 'pinned_version': 1},
    ))[0]

    detail = _run(agent, scope, '/workflow alert_pipeline')
    assert detail.ok, detail.message
    msg = detail.message
    assert '步骤：\n' in msg
    assert '1. fetch：脚本 拉取告警（拉最近 2 分钟告警）' in msg
    assert '2. judge：模型 + skill 研判规则（按告警等级与白名单判定）；当 fetch.count > 0，分支：高危→notify、低危→archive' in msg
    assert '3. notify：子工作流 通知值班（发飞书）' in msg
    assert '4. archive：工具 read_file（写归档）' in msg
    assert '步骤：4 个' not in msg
    assert f"被使用：监控 告警巡检监控（{job['job_id']}）" in msg
    assert '运行摘要：共 1 次' in msg and '连续失败 1 次' in msg
    assert '描述：自动拉取并研判告警' in msg
    assert secret not in msg
    assert '/Users/synth' not in msg
    assert '{"error"' not in msg
    if surface_kind == 'feishu_user':
        assert '可在对话中让助手发送完整描述' in msg
        assert len(msg) <= MAX_MESSAGE_CHARS
    else:
        assert '详' * 1800 in msg


def test_view_text_redacts_json_fields_before_flattening_and_hides_truncated_payloads():
    from agent_py_agent.agent.gateway_parts.asset_view_control import (
        _subworkflow_id,
        clean_view_text,
    )

    for raw in ('{"password": "my secret phrase", "host": "db"}', '{"password": {"raw": "hunter2", "iv": "abc"}}',
                '{"api_key": "plain secret token", "endpoint": "https://example.com"}'):
        text = clean_view_text(raw)
        assert not any(secret in text for secret in ('secret phrase', 'hunter2', 'iv: abc', 'secret token')), text
    prefixed = clean_view_text('SCRIPT_EXECUTION_FAILED: {"message": "connect refused", "token": "abc def"}')
    assert prefixed == 'SCRIPT_EXECUTION_FAILED: message: connect refused'
    truncated = clean_view_text('SCRIPT_EXECUTION_FAILED: {"message": "connect refused", "detail": "cut')
    assert truncated == 'SCRIPT_EXECUTION_FAILED: （原始详情已省略）'
    assert clean_view_text('步骤 [1] 失败') == '步骤 [1] 失败'
    assert _subworkflow_id({'mode': 'notification', 'config': {'workflow_id': 'child_wf'}}) == ''
    assert _subworkflow_id({'mode': 'subworkflow', 'config': {'workflow_id': 'child_wf'}}) == 'child_wf'


def test_schedule_rule_summary_counts_rules_hidden_on_im():
    from agent_py_agent.agent.gateway_parts.schedule_control import _per_rule

    rules = [{'id': f'rule{i}'} for i in range(1, 14)]
    rules[-1]['target'] = 'workflow:triage_wf'
    shown, hidden = rules[:12], rules[12:]
    text = _per_rule(shown, True, lambda row: row.get('target', ''), '无（由模型按提示词执行）', hidden)
    assert text.startswith('rule1→无') and text.endswith('；其余 1 条规则略')
    assert _per_rule(shown, True, lambda row: '', '无', hidden) == '无'


# 单条坏记录不得清空 /script、/workflow、/skill 列表或监控反查；保留可读项并按项列出坏记录 ID 与简明原因。
def test_asset_views_isolate_unreadable_records_with_per_item_error_lines(tmp_path):
    agent = SimpleAgent(
        AgentConfig(
            model_backend='echo',
            my_agent_home=str(tmp_path / 'home'),
            my_agent_owner_provider='feishu',
            my_agent_owner_kind='user',
            my_agent_owner_id='ou_s2_tol',
            enable_plugins=False,
        ),
        tmp_path,
    )
    scope = GatewayControlScope(
        'ou_s2_tol',
        'feishu',
        'p2p_s2_tol',
        resolved_owner=OwnerIdentity.provider_user('feishu', 'ou_s2_tol'),
    )
    _seed(agent, 'u_')
    home = agent.home_paths.owner_home_dir

    import sqlite3

    from agent_py_agent.agent.assets.datasource_store import DatasourceStore
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor, DataSourceSpec
    from agent_py_agent.agent.assets.script_store import ScriptStore

    ext_ws = tmp_path / 'ext_scenario_ws'
    ext_ws.mkdir()
    ext_db = ext_ws / 'scenario.sqlite'
    with sqlite3.connect(ext_db) as conn:
        conn.execute('CREATE TABLE items(id INTEGER PRIMARY KEY)')
    DatasourceStore(home).save_datasource(
        {'datasource_id': 'ext-scenario', 'kind': 'sqlite', 'title': '跨区库', 'database_path': str(ext_db)},
        scope='owner',
        workspace_root=ext_ws,
    )
    ScriptStore(home, workspace_root=ext_ws).save_script(
        AssetDescriptor('u_ext', 'script', '跨区采集',
                        data_sources=(DataSourceSpec('ext-scenario', 'sqlite', query_scope={'access': 'read'}),)),
        'print(1)\n',
    )

    bad_script = home / 'scripts' / 'bad_script'
    bad_script.mkdir(parents=True)
    (bad_script / 'script.json').write_text('{corrupt-script-json\n', encoding='utf-8')

    bad_wf = home / 'workflows' / 'bad_wf'
    bad_wf.mkdir(parents=True)
    (bad_wf / 'workflow.json').write_text(
        '{"id": "bad_wf", "kind": "workflow", "name": "坏流程", "steps": [{"step_id": "s1", "name": "s1", "mode": "no_such_mode"}]}\n',
        encoding='utf-8',
    )

    bad_skill = home / 'skills' / 'bad_skill'
    bad_skill.mkdir(parents=True)
    (bad_skill / 'SKILL.md').write_text('---\nname: bad_skill\ndescription: 损坏侧元数据\n---\n正文\n', encoding='utf-8')
    (bad_skill / 'skill_meta.json').write_text('{corrupt-skill-meta\n', encoding='utf-8')

    bad_mon_dir = home / 'data' / 'monitors'
    bad_mon_dir.mkdir(parents=True, exist_ok=True)
    (bad_mon_dir / 'bad_mon.json').write_text('{corrupt-monitor-binding\n', encoding='utf-8')

    scripts_res = _run(agent, scope, '/script')
    assert scripts_res.ok
    assert '汇总（u_sum） v1 运行0次 最近状态 未运行 被2处引用' in scripts_res.message
    assert '跨区采集（u_ext） v1 运行0次 最近状态 未运行 被0处引用' in scripts_res.message
    assert '读取失败：bad_script — ' in scripts_res.message
    assert 'JSON' in scripts_res.message
    assert any(code.startswith('script:bad_script:') for code in scripts_res.details['load_error_codes'])

    bad_script_detail = _run(agent, scope, '/script bad_script')
    assert not bad_script_detail.ok and bad_script_detail.error_code == 'ASSET_VIEW_UNAVAILABLE'
    assert 'bad_script' in bad_script_detail.message and 'JSON' in bad_script_detail.message

    workflows_res = _run(agent, scope, '/workflow')
    assert workflows_res.ok
    assert '巡检（u_wf） v1 启用 被1个监控使用 最近运行 未运行' in workflows_res.message
    assert '旧流程（u_plain） v1 启用 被0个监控使用 最近运行 未运行' in workflows_res.message
    assert '读取失败：bad_wf — ' in workflows_res.message
    assert any(code.startswith('workflow:bad_wf:') for code in workflows_res.details['load_error_codes'])
    assert any(code.startswith('monitor:bad_mon:') for code in workflows_res.details['load_error_codes'])

    skills_res = _run(agent, scope, '/skill')
    assert skills_res.ok
    assert 'u_demo（u_demo） v1.0.0 自建' in skills_res.message
    assert '读取失败：bad_skill — ' in skills_res.message
    assert any(code.startswith('skill:bad_skill:') for code in skills_res.details['load_error_codes'])
