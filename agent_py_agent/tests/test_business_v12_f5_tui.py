"""W12 消费冻结协议的组件验收；不把协议 fake 当真实领域联调。"""
from __future__ import annotations

import importlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.plugin_host.contracts import DomainResult
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import validate_object
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.tests.test_v15_w11_tui_navigation import NavigationClient, agent_row

# 领域替身的宿主身份只供真实 execute_business 复核；它不读写这个路径。
FIXTURE_HOST = SimpleNamespace(home_paths=SimpleNamespace(owner_id='local/tui-fixture',
    owner_home_dir=Path('/nonexistent/tui-business-fixture')), config=SimpleNamespace(business_spaces_enabled=True))
# 领域端口抛原错误；HTTP 状态、state 与 effect_outcome 仍由真实生产者映射。
DOMAIN_ERRORS = {403: lambda: BusinessError('BUSINESS_ACCESS_DENIED'),
                 409: lambda: BusinessError('REVISION_CONFLICT'),
                 503: lambda: OSError('dispatch outcome lost')}


def module(name):
    path = 'agent_py_agent.cli.' + name
    assert importlib.util.find_spec(path) is not None, f'尚未实现 {path}'
    return importlib.import_module(path)










def client(transport):
    return module('space_commands').BusinessClient(transport)


























# LLM: 只渲染内存快照；快捷键在前，正总量团队及驻留徽标在末尾，未知运行数保持未知。
# 函数用途: 检查干净底栏的控制提示、后台 Agent 和驻留进程排列。
def test_footer_orders_team_and_watch_after_existing_controls():
    from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, _render_footer
    runtime = TuiRuntime('thread-main')
    assert 'background_agent_count' in TuiRenderContext.__dataclass_fields__
    context = TuiRenderContext(width=200, background_process_count=1,
                               background_agent_count=4, background_agent_running_count=None)
    text = ''.join(x[1] for x in _render_footer(runtime.store.snapshot(), context))
    assert '/route' not in text and '简洁' not in text and '详细' not in text
    assert text.index('F4') < text.index('F6 原生模式') < text.index('后台Agent：运行 未知 / 总 4')
    assert text.index('F6 原生模式') < text.index('后台驻留 1') < text.index('后台Agent：运行 未知 / 总 4')
    assert text.endswith(' · ⚡ 后台驻留 1 项 · 后台Agent：运行 未知 / 总 4')


def run_web(script, **fixtures):
    path = Path(__file__).resolve().parents[1] / 'static/business_space_ui/app.js'
    assert path.is_file(), '参考 Web 尚未实现'
    node = shutil.which('node')
    assert node, '此验收需要 Node 来运行前端协议测试'
    constants = ''.join(f'const {name} = {json.dumps(value, ensure_ascii=False)};\n' for name, value in fixtures.items())
    result = subprocess.run([node, '-e', f'const ui = require({json.dumps(str(path))});\n' + constants + script],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr






def test_web_has_six_real_panels_and_no_sample_success():
    path = Path(__file__).resolve().parents[1] / 'static/business_space_ui/index.html'
    assert path.is_file()
    html = path.read_text()
    for name in ('controller', 'materials', 'packages', 'team', 'executions', 'delivery'):
        assert f'data-panel="{name}"' in html
    run_web(r'''
const assert=require('node:assert/strict');
assert.equal(ui.displayUnknown(null), '未知');
assert.equal(ui.displayUnknown(0), '0');
const api = new ui.BusinessClient(async () => ({ok:false,status:401}), () => '');
api.call('spaces.list', {}).then(() => {throw Error('401被当成功')}, e => assert.equal(e.status,401));
const invented = new ui.BusinessClient(async () => ({ok:true,status:200,json:async()=>({ok:true,data:{items:[]}})}));
invented.call('spaces.list', {}).then(() => {throw Error('虚构 ok 回执被当成功')}, e => assert.equal(e.status,200));
''')




# LLM: pytest用NavigationClient组件数据注入ANSI序列和长名称，再以窄宽度渲染团队块；核控制字符清除和多行输出，不把替身当nullable空间的真实HTTP验证。
# 函数用途: 检查后台团队的长名称能安全显示，不泄漏终端转义码。
def test_business_list_terminal_text_is_sanitized_and_wrapped():
    from agent_py_agent.cli.chat_parts.tui_block_renderer import (
        TuiRenderContext,
        _render_background_activity,
    )
    nav = TuiAgentNavigationState(TuiRuntime('main-render'))
    fixture = NavigationClient()  # 仅renderer组件数据，不冒充nullable空间的真实HTTP验证。
    fixture.spaces = []
    fixture.agents = [{**agent_row('ag_A'), 'name': '\x1b[31m名字' + '长' * 120}]
    agents = module('chat_parts.tui_background_agents').TuiBackgroundAgents(fixture)
    nav.update_business_agents(agents)
    nav.move_selection(1)
    nav.enter_selected()
    block = next(x for x in nav.active_runtime().store.snapshot().active_blocks if x.block_id == 'business:team-list')
    lines = _render_background_activity(block, TuiRenderContext(width=50))
    assert all('\x1b' not in ''.join(x[1] for x in line) for line in lines)
    assert len(lines) > 4








# LLM: pytest用组件名册及记录型加载回调驱动导航更新，断言列表层不加载正文、打开后仅刷新当前助手；不读取真实消息或证明领域HTTP接线。
# 函数用途: 检查后台会话按当前可见目标刷新，不预读未打开的对话。
def test_open_business_conversation_refreshes_only_the_visible_thread(monkeypatch):
    nav = TuiAgentNavigationState(TuiRuntime('main-refresh'))
    fixture = NavigationClient()  # 可见页刷新是消费端组件测试，不宣称领域HTTP接线通过。
    fixture.spaces = []
    fixture.agents = [agent_row('ag_A')]
    agents = module('chat_parts.tui_background_agents').TuiBackgroundAgents(fixture)
    calls = []
    monkeypatch.setattr(nav, '_load_business_conversation', lambda thread, runtime: calls.append(thread))
    nav.update_business_agents(agents)
    assert calls == []
    nav.move_selection(1)
    nav.enter_selected()
    assert calls == []
    nav.move_selection(1)
    nav.enter_selected()
    assert calls == ['ag_A']
    nav.update_business_agents(agents)
    assert calls == ['ag_A', 'ag_A']










def test_cached_background_scheduling_is_labeled_as_previous_observation():
    background = module('chat_parts.tui_background_agents')
    agents = background.TuiBackgroundAgents(NavigationClient())
    row = agent_row('ag_A')
    agents._pages['unassigned'] = {'items': (row,), 'coverage': 'complete', 'next_cursor': None}
    agents._scheduling_cache['ag_A'] = {'state': 'running', 'reason_code': ''}
    assert '上次查看调度：running' in '\n'.join(agents.lines())
    agents._pages['unassigned']['items'] = ({**row, 'scheduling': {'state': 'idle'}},)
    text = '\n'.join(agents.lines())
    assert '调度：idle' in text and '上次查看调度' not in text
