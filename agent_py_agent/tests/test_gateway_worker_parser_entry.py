# LLM: 测正式parser.main到原dispatcher，不以直接调用dispatcher代替CLI接线；缺原C模式必须在任何配置/扩展/Home副作用前拒绝。
# 模块用途: 防止真实worker被普通命令解析器拒绝，并保普通Count0的原轻量/管理入口。


from agent_py_agent.cli import parser


def test_ordinary_fast_chat_still_uses_original_dispatch(monkeypatch):
    from agent_py_agent.cli import chat_command_parser

    calls = []
    monkeypatch.setattr(chat_command_parser, '_cmd_chat', lambda args: calls.append(args) or 7)
    assert parser.main(['--plain']) == 7
    assert len(calls) == 1 and calls[0].command == 'chat' and calls[0].plain
