"""W11 TUI 消费端验收：底栏控制提示、route 设置接线与旧 delegate 退役；领域接口用明确隔离桩。"""
from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.control_commands import (
    ConversationControlCommand,
    ConversationControlResult,
)
from agent_py_agent.cli.chat_parts import control_runtime as control
from agent_py_agent.cli.chat_parts import tui_agent_navigation as navigation
from agent_py_agent.cli.chat_parts.tui_block_renderer import (
    TuiRenderContext,
    _render_footer,
    tui_render_context_key,
)
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime


# LLM: route 仍参与原缓存键，但不再显示在底栏；驻留进程数只作尾标。
# 函数用途: 核对路由设置不污染控制提示，零驻留进程不占底栏。
def test_footer_route_counts_and_cache_key():
    runtime = TuiRuntime('thread-footer')
    first = TuiRenderContext(width=240, route_enabled=False, background_process_count=7)
    second = TuiRenderContext(width=240, route_enabled=True, background_process_count=7)
    snapshot = runtime.store.snapshot()
    text = ''.join(part[1] for part in _render_footer(snapshot, first))
    assert '/route' not in text and '简洁' not in text
    assert text.index('F4') < text.index('F6') < text.index('后台驻留 7')
    assert text.endswith(' · ⚡ 后台驻留 7 项')
    assert _render_footer(snapshot, first) == _render_footer(snapshot, second)
    assert tui_render_context_key(snapshot, first) != tui_render_context_key(snapshot, second)
    empty = ''.join(p[1] for p in _render_footer(snapshot, TuiRenderContext(width=240, background_process_count=0)))
    assert '/route' not in empty and '后台驻留' not in empty
    assert empty.startswith('  ? 快捷键 · F4 权限')


# LLM: 后台进程观察页仍保留原导航提示，只移除路由状态显示。
# 函数用途: 防止子页面底栏残留 /route 前缀。
@pytest.mark.parametrize('route', [None, False, True])
def test_navigation_footers_keep_controls_without_route(route):
    snapshot = TuiRuntime('thread-footer-navigation').store.snapshot()
    text = ''.join(p[1] for p in _render_footer(snapshot, TuiRenderContext(
        width=240, route_enabled=route, background_watch_active=True)))

    assert text.startswith('  Ctrl+G') and 'Ctrl+G / Esc 返回 · 后台进程只读观察 · ↑↓ 切换输出' in text
    assert '/route' not in text


# LLM: 新route_mode尚未集成，桩只验证CLI适配器入参与控制边界，不证明真实设置持久化。
# 函数用途: 安装父代理约定的公开接口并留下精确调用证据。
def route_stub(monkeypatch):
    module = ModuleType('agent_py_agent.agent.conversation.route_mode')
    calls = []

    # LLM: 返回结构化控制结果，不产生任何文件或偏好写入。
    # 函数用途: 记录本地控制使用的准确线程与可信actor。
    def execute(agent, command, thread, *, actor_id='', channel=''):
        calls.append((agent, command, thread, actor_id, channel))
        return ConversationControlResult('route', True, '模式已读取', details={'enabled': True, 'source': 'thread', 'revision': 2})

    # LLM: 只读接口的值来自明确桩，不由显示文案推断。
    # 函数用途: 返回可用于底栏的设置快照。
    def setting(agent, thread, *, actor_id='', channel=''):
        calls.append((agent, thread, actor_id, channel))
        return {'enabled': True, 'source': 'thread', 'revision': 2}

    module.execute_route_control, module.route_setting = execute, setting
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return calls


# LLM: direct需要canonical thread；从现有store解析，不创建新线程或停止工作。
# 函数用途: 为本地route接线提供准确线程和正在运行的回合。
def local_execution():
    thread = SimpleNamespace(thread_id='thread-real', canonical_user_id='user-trusted')
    agent = SimpleNamespace(conversation_store=SimpleNamespace(threads=SimpleNamespace(load=lambda identifier: thread)))
    state = control.ChatControlState(True, 0, '正在工作', 0.0, 'thread-real', request_id='request-running')
    return control.ChatControlExecution(agent, False, state), thread


# LLM: route不可落入本地stop默认分支，切换也不能取消当前回合。
# 函数用途: 验证direct route调用共享接口和原thread，不调用停止。
def test_direct_route_uses_public_shared_control(monkeypatch):
    calls = route_stub(monkeypatch)
    execution, thread = local_execution()
    monkeypatch.setattr(control, '_execute_local_stop', lambda execution, command: pytest.fail('route错误停止当前工作'))
    command = ConversationControlCommand('route', value='true')
    assert control.execute_chat_control(execution, command).ok
    assert calls == [(execution.agent, command, thread, 'user-trusted', 'chat')]
    assert control.chat_route_setting(execution.agent, 'thread-real') == {'enabled': True, 'source': 'thread', 'revision': 2}


# LLM: 所有delegate参数只回迁移提示，连非法参数也不能进入旧偏好/stop路径。
# 函数用途: 断言旧命令无写入且不触发本地执行控制。
@pytest.mark.parametrize('value', ['', 'enable', 'disable', 'status', 'true', 'nonsense extra'])
def test_delegate_retirement_never_mutates_or_stops(monkeypatch, value):
    execution, _ = local_execution()
    monkeypatch.setattr(control, '_execute_local_control', lambda execution, command: pytest.fail('delegate进入旧控制'))
    result = control.execute_chat_control(execution, ConversationControlCommand('delegate', value=value, valid=False, usage='old'))
    assert '/route' in result.message and '迁移' in result.message


# LLM: Gateway仍沿/control发结构化命令的原值，不发送prompt或新造route接口。
# 函数用途: 核对route序列化及原Gateway控制入口。
@pytest.mark.parametrize('value', ['true', 'false', 'status', ''])
def test_gateway_route_serialization_keeps_argument(monkeypatch, value):
    command = ConversationControlCommand('route', value=value)
    assert control._command_text(command) == ('/route ' + value).rstrip()
    execution, _ = local_execution()
    seen = []

    # LLM: 只替换已有credentialed运输边界，不把它当HTTP往返验收。
    # 函数用途: 确认Gateway模式沿用原控制方法且命令不变。
    def gateway(execution, command, *, message_id, target_control_message_id):
        seen.append(command)
        return ConversationControlResult('route', True, 'gateway')

    monkeypatch.setattr(control, '_credentialed_gateway_control', gateway)
    gateway_execution = control.ChatControlExecution(execution.agent, True, execution.state)
    assert control.execute_chat_control(gateway_execution, command).ok and seen == [command]


# LLM: 真实旧parser可能把参数标invalid，迁移提示必须在usage及持久outbox之前返回。
# 函数用途: 验证plain/TUI原始入口的所有delegate参数只提示、不发送。
@pytest.mark.parametrize('suffix', ['', ' enable', ' disable', ' status', ' nonsense extra'])
def test_delegate_raw_entry_never_writes_even_when_parser_rejects(suffix):
    from agent_py_agent.cli.chat_parts.slash_commands import _handle_control_command
    from agent_py_agent.cli.chat_parts.tui_actions import _tui_control_or_im_only_refusal

    printed = []
    ctx = SimpleNamespace(print_line=printed.append, control_executor=lambda command: pytest.fail('旧delegate不应运输'))
    assert _handle_control_command('/delegate' + suffix, ctx, False)
    assert len(printed) == 1 and '迁移' in printed[0] and '/route' in printed[0]
    runtime = TuiRuntime('raw-delegate')
    command, handled = _tui_control_or_im_only_refusal(SimpleNamespace(tui_runtime=runtime), '/delegate' + suffix)
    assert handled and command.kind == 'delegate'


# LLM: route状态读取不能因无绑定创建会话，也不能取旧delegate数据补默认值。
# 函数用途: 断言只解析已有线程，无线程时显示未知。
def test_route_setting_no_thread_is_unknown_and_does_not_create(monkeypatch):
    calls = route_stub(monkeypatch)
    agent = SimpleNamespace(conversation_store=SimpleNamespace(threads=SimpleNamespace(
        resolve_report=lambda *, channel, channel_conversation_id, channel_user_id: (None, None),
        get_or_create=lambda facts: pytest.fail('只读状态创建了线程'))))
    assert control.chat_route_setting(agent, 'old-session')['enabled'] is None
    assert calls == []


# LLM: 写设置后发生I/O错误不能反推未写入；适配器保留unknown而不是伪报成功/未修改。
# 函数用途: 验证direct路由故障既不停止任务，也不声称设置已经保存。
def test_direct_route_failure_is_explicit_unknown(monkeypatch):
    route_stub(monkeypatch)
    execution, _ = local_execution()
    module = sys.modules['agent_py_agent.agent.conversation.route_mode']

    # LLM: 模拟明确的I/O失败，不能让测试误入默认停止分支。
    # 函数用途: 在共享控制调用边界返回不可确认故障。
    def failed(agent, command, thread, *, actor_id='', channel=''):
        raise OSError('simulated I/O error')

    monkeypatch.setattr(module, 'execute_route_control', failed)
    result = control.execute_chat_control(execution, ConversationControlCommand('route', value='true'))
    assert not result.ok and result.delivery_status == 'unknown' and '未确认' in result.message


# LLM: 不只测renderer字段存在，还通过真实context factory连上同一导航快照。
# 函数用途: 核对route设置从导航传到渲染上下文。
def test_render_context_factory_wires_route(monkeypatch):
    from agent_py_agent.cli.chat_parts.tui_interaction import TuiInteractionState
    from agent_py_agent.cli.chat_parts.tui_transcript import TuiTranscriptModeState
    from agent_py_agent.cli.chat_parts.tui_ui_setup import _make_render_context_factory

    nav = navigation.TuiAgentNavigationState(TuiRuntime('thread-main'))
    params = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(agent_name='test'), root=''),
                             tui_runtime=nav.root_runtime, agent_navigation=nav)
    factory = _make_render_context_factory(params, TuiInteractionState(), TuiTranscriptModeState())
    assert factory(240).route_enabled is None
    nav.update_route_setting({'enabled': True})
    assert factory(240).route_enabled is True
    nav.update_route_setting({'enabled': False})
    assert factory(240).route_enabled is False
