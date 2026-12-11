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


# LLM: 两个 owner 同一 home 根：本机主 owner 走 TUI 通道，飞书群 owner 走 feishu 通道。
# 函数用途: 返回 (agent, scope, prefix) 两组参数。


# LLM: 经完整 Gateway 控制入口（含命令目录鉴权与 owner 解析）执行。
# 函数用途: 执行一条查看命令。
def _run(agent, scope, text):
    return execute_gateway_conversation_control(agent, gateway_paths(agent), parse_conversation_control(text), scope)


# LLM: 列表、详情、无描述、缺失 ID 在两个通道逐项一致，只有空间标签不同。
# 函数用途: 验证三类查看命令的列表与详情。


# LLM: 两个 owner 互相看不到对方的资产；/skills 仍走原学习候选命令。
# 函数用途: 验证 owner 隔离与 /skills 不变。


# LLM: TUI 直连（不经 Gateway）与经 Gateway 的 TUI 输出同一正文。
# 函数用途: 验证直连入口一致。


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
