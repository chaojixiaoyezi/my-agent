"""命令行收到不存在的编号：说一句人话并返回 2，不吐程序报错，也不留下半份记录。"""
from __future__ import annotations

import pytest

from agent_py_agent.cli.parser import main as cli_main


@pytest.mark.parametrize("argv, words", [
    (["background-main-agent", "bind-task", "--thread-id", "thread-nope", "--task-id", "task-nope", "--goal", "x"], "没有这个会话：thread-nope"),
    (["subagents", "context", "nope-1"], "子代理运行记录不存在：nope-1"),
])
def test_an_unknown_number_is_answered_in_words(tmp_path, monkeypatch, capsys, argv, words):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert cli_main(argv) == 2
    assert words in capsys.readouterr().out
    assert not list((tmp_path / "home").rglob("*nope*"))
