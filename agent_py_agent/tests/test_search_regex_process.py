"""模型给的正则在子进程里跑：慢正则到时限就停、说清楚停在哪，命中结果与原来一致，取消和收口都不留进程。"""
from __future__ import annotations

import re
import sys
import threading

import pytest

from agent_py_agent.agent.common import regex_process
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.common.regex_process import RegexProcess
from agent_py_agent.agent.tooling import _filesystem_helpers as helpers
from agent_py_agent.agent.tooling import _filesystem_search as search

SLOW_LINE = "a" * 27 + "!"  # (a+)+$ 在这一行要试上亿种拆法


@pytest.fixture
def started(monkeypatch):
    """记下每个正则子进程，以及它收到第一批正文的时刻。"""
    seen = []

    class Recorded(RegexProcess):
        def __init__(self, regex):
            super().__init__(regex)
            self.asked = threading.Event()
            seen.append(self)

        def search(self, texts):
            self.asked.set()
            return super().search(texts)

    monkeypatch.setattr(search, "RegexProcess", Recorded, raising=False)
    return seen


def _assert_all_gone(started):
    assert started
    for regex in started:
        assert regex.process.poll() is not None
        assert regex.process.stdin.closed and regex.process.stdout.closed


@pytest.mark.parametrize("form", ["cursor", "no_rg", "look_ahead"])
def test_slow_pattern_stops_at_the_limit_and_says_where(tmp_path, monkeypatch, form):
    (tmp_path / "notes.txt").write_text(f"first aaa\n{SLOW_LINE}\nlast aaa\n", encoding="utf-8")
    monkeypatch.setattr(helpers, "_FALLBACK_SCAN_MAX_SECONDS", 1.0)
    monkeypatch.setattr(search, "_FALLBACK_SCAN_MAX_SECONDS", 1.0)
    params = {"query": "(a+)+$"}
    if form == "cursor":
        params["cursor"] = ""
    elif form == "no_rg":
        monkeypatch.setattr(search.shutil, "which", lambda _name: None)
    else:
        params["query"] = "(?=a)(a+)+$"  # rg 不支持前瞻，改由 Python 语义接手

    result = search.SearchTextTool(tmp_path, max_matches=10).execute(params)

    facts = result.result_envelope["search_result"]
    assert "regex_time_limit" in facts["issues"]
    assert facts["scan_complete"] is False
    assert facts["suggested_actions"] == ["rewrite_regex", "use_literal"]
    assert "notes.txt:1: first aaa" in result.output  # 停下之前算完的行照常交出
    assert "notes.txt:3" not in result.output
    assert "停在 notes.txt:2 这一行" in result.output and "literal=true" in result.output
    if form == "cursor":  # 从停下的那一行续页走不动，要直接说原因
        again = search.SearchTextTool(tmp_path, max_matches=10).execute(params | {"cursor": facts_cursor(result)})
        assert not again.ok
        assert "停在 notes.txt:2 这一行" in again.output and "停在 notes.txt:2 这一行" in again.next_action


def facts_cursor(result):
    return result.result_envelope["cursor"]


@pytest.mark.parametrize("mode", ["content", "line_numbers", "count", "files_with_matches"])
@pytest.mark.parametrize("query", [r"foo\s+\w+$", r"(?<!x)foo", r"(?i)FOO", r"^$", "甲.乙"])
def test_results_equal_the_python_engine_on_every_page_form(tmp_path, monkeypatch, started, mode, query):
    monkeypatch.setattr(search.shutil, "which", lambda _name: None)
    texts = {}
    for index in range(6):
        lines = [f"foo bar{index}", "xfoo", "", "甲丙乙", "Foo\tz", "nothing here"][index % 3:] * (index + 1)
        texts[f"f{index}.txt"] = lines
        (tmp_path / f"f{index}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    expected = [(name, number) for name, lines in texts.items() for number, line in enumerate(lines, 1) if re.search(query, line)]
    tool = search.SearchTextTool(tmp_path, max_matches=500)
    params = {"query": query, "output_mode": mode, "limit": 500}

    found = {"offset": tool.execute(params).output, "cursor": ""}
    cursor = ""
    while True:  # 每页只要两条，逐页拼起来
        page = tool.execute(params | {"limit": 2, "cursor": cursor})
        assert page.ok, page.output
        found["cursor"] += "\n" + page.output
        cursor = facts_cursor(page)
        if not cursor:
            break

    for form, text in found.items():
        if mode in ("content", "line_numbers"):
            seen = [(name, int(number)) for name, number in re.findall(r"(f\d\.txt):(\d+)", text)]
            assert seen == expected, form
        elif mode == "files_with_matches":
            assert re.findall(r"^(f\d\.txt)$", text, re.M) == list(dict.fromkeys(name for name, _ in expected)), form
        else:
            counts = {name: int(number) for name, number in re.findall(r"^(f\d\.txt): ?(\d+)$", text, re.M)}
            assert counts == {name: sum(row[0] == name for row in expected) for name, _ in expected}, form
    _assert_all_gone(started)


def test_hits_before_a_bad_byte_or_a_byte_limit_are_kept(tmp_path, monkeypatch, started):
    monkeypatch.setattr(search.shutil, "which", lambda _name: None)
    (tmp_path / "bad.txt").write_bytes(b"foo one\nfoo two\n\xff\xfe\nfoo three\n")
    bad = search.SearchTextTool(tmp_path, max_matches=10).execute({"query": "fo+"})
    assert "bad.txt:1: foo one" in bad.output and "bad.txt:2: foo two" in bad.output
    assert "source_decode_error" in bad.result_envelope["search_result"]["issues"]

    (tmp_path / "bad.txt").write_text("foo one\nfoo two\nfoo three\n", encoding="utf-8")
    monkeypatch.setattr(search, "_SEARCH_READ_MAX_BYTES", 16)
    short = search.SearchTextTool(tmp_path, max_matches=10).execute({"query": "fo+"})
    assert "bad.txt:1: foo one" in short.output and "bad.txt:2: foo two" in short.output
    assert "read_byte_limit" in short.result_envelope["search_result"]["issues"]
    _assert_all_gone(started)


def test_cancel_ends_a_running_pattern(tmp_path, monkeypatch, started):
    (tmp_path / "notes.txt").write_text(f"{'a' * 60}!\n", encoding="utf-8")
    token, outcome = CancellationToken(), []

    def run():
        with bind_cancellation_token(token):
            try:
                outcome.append(search.SearchTextTool(tmp_path, max_matches=10).execute({"query": "(a+)+$", "cursor": ""}))
            except ToolCancelled as exc:
                outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    while not started:
        assert worker.is_alive()
        worker.join(0.01)
    assert started[0].asked.wait(30)
    token.cancel()
    worker.join(30)
    assert not worker.is_alive()
    assert isinstance(outcome[0], ToolCancelled)
    _assert_all_gone(started)


@pytest.mark.parametrize("cursor", [True, False])
def test_a_process_that_cannot_start_is_reported_as_such(tmp_path, monkeypatch, cursor):
    (tmp_path / "notes.txt").write_text("foo\n", encoding="utf-8")
    monkeypatch.setattr(search.shutil, "which", lambda _name: None)

    def refuse(_regex):
        raise OSError(35, "Resource temporarily unavailable")

    monkeypatch.setattr(search, "RegexProcess", refuse)
    result = search.SearchTextTool(tmp_path, max_matches=10).execute({"query": "fo+"} | ({"cursor": ""} if cursor else {}))
    assert not result.ok
    assert "Resource temporarily unavailable" in result.output


def test_answers_stop_where_the_process_was_ended():
    regex = RegexProcess(re.compile("b$"))
    try:
        assert regex.search(["ab", "", "\ud800b", "ba"]) == [True, False, True, False]
        regex.process.kill()
        regex.process.wait(30)
        assert regex.search(["ab"]) == []
    finally:
        regex.process.stdin.close()
        regex.process.stdout.close()


@pytest.mark.skipif(sys.platform == "win32", reason="系统没有按进程限 CPU 时间的接口")
def test_a_child_that_nobody_ends_any_more_ends_itself(monkeypatch):
    """12-22 实测：慢正则正在算时宿主进程被强杀或退出，子进程没有人结束，一直占满一个核。"""
    monkeypatch.setattr(regex_process, "_JUDGE_SECONDS", 0.5)
    regex = RegexProcess(re.compile("(a+)+$"))
    try:
        regex.process.stdin.write(regex.request(["a" * 60 + "!"]))
        assert regex.process.wait(60) != 0
    finally:
        regex.process.kill()
        regex.process.communicate()
