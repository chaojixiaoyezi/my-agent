"""用户可见正文里的内部协议标记判定（vtm，2026-10-03）。

背景：旧实现在整段正文里用子串 `find` 找 `[run_`、`[subagent_` 这类标记，回复里只要出现
`self._run_cache[run_id] = ...` 这种代码，就从那里被整段截掉（projection_status=
internal_protocol_removed）。本文件钉住新判定：只有【独占行首的完整内部标签】才算协议，
普通文字、行内代码、代码块里的下标一律原样送达。
"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.conversation.channels import project_user_reply
from agent_py_agent.agent.conversation.user_visible_text import (
    sanitize_user_visible_text,
)

# 本次被截断的真实原文片段：正文里出现 Python 下标写法。
_TRUNCATED_EXCERPT = (
    "问题：347 行在窗口内也把结果写进缓存。\n"
    "```python\n"
    "344:  cached = self._run_cache.get(run_id)\n"
    "347:  self._run_cache[run_id] = (signature, self.load(run_id))\n"
    "```\n"
    "同样的问题也出现在 items[subagent_id] 和 calls[tool_call_index] 里。"
)

_SUBSCRIPT_SAMPLES = (
    "self._run_cache[run_id] = (signature, self.load(run_id))",
    "items[subagent_id] = item",
    "calls[tool_call_index] += 1",
    "results[tool_result_count] = 0",
)

# 拼出来的工具调用开标签，只用于构造“正文里单独提到一次”的场景；不成对、也不独占整行。
_BARE_TOOL_MARKER = "[" + "tool_call" + "]"


@pytest.mark.parametrize("sample", _SUBSCRIPT_SAMPLES)
def test_bracket_subscript_in_plain_prose_is_kept(sample: str) -> None:
    result = sanitize_user_visible_text(f"说明如下：\n{sample}\n以上。")
    assert result.removed_protocol is False
    assert sample in result.content
    assert sanitize_user_visible_text(sample).removed_protocol is False


@pytest.mark.parametrize("sample", _SUBSCRIPT_SAMPLES)
def test_bracket_subscript_in_inline_code_is_kept(sample: str) -> None:
    text = f"修复处是 `{sample}` 这一行。"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


@pytest.mark.parametrize("sample", _SUBSCRIPT_SAMPLES)
def test_bracket_subscript_in_fenced_code_block_is_kept(sample: str) -> None:
    text = f"```python\n{sample}\n```"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


def test_truncated_excerpt_reaches_user_intact() -> None:
    """本次真实截断的回归：整段（含代码块与行内下标）必须原样送出。"""
    result = sanitize_user_visible_text(_TRUNCATED_EXCERPT)
    assert result.removed_protocol is False
    assert result.content == _TRUNCATED_EXCERPT
    assert "self._run_cache[run_id] = (signature, self.load(run_id))" in result.content
    assert "items[subagent_id]" in result.content
    assert "calls[tool_call_index]" in result.content


def test_truncated_excerpt_projection_status_is_not_internal() -> None:
    projection = project_user_reply(_TRUNCATED_EXCERPT)
    assert projection.projection_status != "internal_protocol_removed"
    assert projection.content == _TRUNCATED_EXCERPT
    assert projection.internal_signal is False


# 宿主真实生成的每一种内部标记：整行出现时仍必须被剥掉。
_LINE_LEADING_MARKERS = (
    "[natural-user-reply]",
    "[RUN_CONTEXT_PRESSURE]",
    "[SUBAGENT_RESULT]",
    "[/SUBAGENT_RESULT]",
    "[tool_call]",
    "[/tool_call]",
    "[tool_result]",
    "[/tool_result]",
    "<tool_call>",
    "</tool_call>",
    "<function_call>",
    "</function_call>",
)


@pytest.mark.parametrize("marker", _LINE_LEADING_MARKERS)
def test_real_internal_marker_on_its_own_line_is_still_stripped(marker: str) -> None:
    text = f"给用户的正文\n{marker}\n内部内容"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is True
    assert result.content == "给用户的正文"


@pytest.mark.parametrize("marker", _LINE_LEADING_MARKERS)
def test_real_internal_marker_with_indent_is_still_stripped(marker: str) -> None:
    text = f"给用户的正文\n  {marker}  \n内部内容"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is True
    assert result.content == "给用户的正文"


def test_marker_substring_inside_a_word_is_not_a_marker() -> None:
    """`[run_` 只能以行首完整标签出现才算协议；跟在其它字符后面的不算。"""
    text = "见 prefix[run_1] 与 x[subagent_a] 两处。"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


@pytest.mark.parametrize("prefix", ["[tool_call]", "[run_context]", "[SUBAGENT_RESULT]"])
def test_marker_prefix_inside_a_line_is_not_a_marker(prefix: str) -> None:
    """行首标记之后若还有正文（这一行不是“独占标签”），整行是普通文本，不算协议。

    钉住 mutation M4：去掉“标记后必须整行结束”的约束后，行内出现标记前缀会被误剥。
    """
    text = f"参数 {prefix} 是这行的开头写法，后面还有说明文字。"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


def test_tool_envelope_block_still_stripped() -> None:
    """成对出现的工具块仍按原块正则剥掉，行为不变。"""
    text = "正文开头\n[TOOL_CALL]{\"name\": \"x\"}[/TOOL_CALL]\n正文结尾"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is True
    assert "[TOOL_CALL]" not in result.content
    assert "正文开头" in result.content


def test_bare_tool_marker_mention_is_not_a_block() -> None:
    """正文里单独提一次工具调用标签（没有成对闭标签、也不独占行）不算协议块，不得吞掉后文。"""
    text = f"参数 {_BARE_TOOL_MARKER} 用来标记工具调用开始。"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


def test_bare_tool_marker_line_with_trailing_prose_is_not_a_block() -> None:
    """工具调用标签后同一行还有说明文字时，这一行是普通文本，不是协议块。"""
    text = f"{_BARE_TOOL_MARKER} 是这行的开头写法，后面还有说明文字。"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


@pytest.mark.parametrize("sample", _SUBSCRIPT_SAMPLES)
def test_projection_status_for_subscript_is_not_internal(sample: str) -> None:
    projection = project_user_reply(f"修复处：\n{sample}")
    assert projection.projection_status != "internal_protocol_removed"
    assert sample in projection.content


def test_contains_internal_protocol_is_false_for_subscript_prose() -> None:
    assert sanitize_user_visible_text(_TRUNCATED_EXCERPT).removed_protocol is False


def test_uppercase_tool_marker_alone_on_line_is_stripped() -> None:
    """大写工具调用开标签独占一行、后面没有闭标签（模型输出被截断）时，仍算协议、要剥。

    钉住大小写口径：只按小写匹配会让这类全大写残块漏给用户（旧实现先 casefold，是剥掉的）。
    """
    text = "正文开头\n" + "[" + "TOOL_CALL" + "]\n正文结尾"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is True
    assert ("[" + "TOOL_CALL" + "]") not in result.content
    assert "正文开头" in result.content


@pytest.mark.parametrize("prefix", ["[" + "RUN_" + "]", "[" + "Run_" + "]", "[" + "ruN_" + "]"])
def test_mixed_case_run_marker_at_line_start_is_stripped(prefix: str) -> None:
    """运行标签在行首、大小写混写时仍算协议，要剥。"""
    text = f"正文开头\n{prefix}id 内部内容\n正文结尾"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is True
    assert "内部内容" not in result.content
    assert "正文开头" in result.content


def test_uppercase_marker_in_middle_of_line_is_kept() -> None:
    """大写标记出现在行中间（正文提及、代码下标）不算协议，原样送达。"""
    text = "这句提到 " + "[" + "TOOL_CALL" + "]" + " 但它在行中间，后面还有正文。"
    result = sanitize_user_visible_text(text)
    assert result.removed_protocol is False
    assert result.content == text


def test_memory_context_block_still_stripped() -> None:
    text = "给用户的正文\n<memory-context>\n{\"content\":\"internal\"}"
    result = sanitize_user_visible_text(text)
    assert result.content == "给用户的正文"
    assert result.removed_protocol is True


_NODE_MARKER = "[节点:main:after-tools:1:0123456789abcdef0123456789abcdef]"


@pytest.mark.parametrize("marker", [_NODE_MARKER, "  " + _NODE_MARKER + " \t"])
def test_internal_node_marker_whole_line_removes_only_its_own_line(marker: str) -> None:
    assert project_user_reply(marker, finalized=True).content == ""
    projection = project_user_reply(f"第一行\r\n{marker}\r\n末行", finalized=True)
    assert projection.content == "第一行\r\n末行"
    assert projection.projection_status == "internal_protocol_removed"


@pytest.mark.parametrize("sample", [
    f"说明：`{_NODE_MARKER}`",
    f'"{_NODE_MARKER}"',
    f"“{_NODE_MARKER}”",
    f"> {_NODE_MARKER}",
    f"```text\n{_NODE_MARKER}\n```",
    f"~~~~markdown\n~~~\n{_NODE_MARKER}\n~~~~",
    f"上文\n\n    {_NODE_MARKER}",
    f"{_NODE_MARKER} 用于说明",
    "[节点:main:after-tools:1:展示用例]",
])
def test_internal_node_marker_does_not_hide_quotes_code_or_non_protocol_text(sample: str) -> None:
    assert sanitize_user_visible_text(sample).content == sample
    assert not sanitize_user_visible_text(sample).removed_protocol


@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_leading_indented_marker_survives_repeated_channel_projection(indent: str) -> None:
    code = indent + _NODE_MARKER
    first = project_user_reply(code, finalized=True)
    assert first.content == code
    assert project_user_reply(first.content, finalized=True) == first


# 模型答案可长达约 1 MB，会反复吐同一个标签，也会在闭标签之前被截断；无 GIL 的解释器里一次正则不返回，全部线程都要等它。
@pytest.mark.parametrize("text", [
    "[TOOL_CALL] " + '{"path": "a.txt", "content": "x y"}, ' * 1_500,
    "[TOOL_CALL]\n" * 8_000,
    "[TOOL_CALL]" * 2_000,
    "<function>" * 12_000,
    "<tool_call " * 12_000,
    "<a_b \n" * 20_000,
    "<tool_call>x</tool_call>a" + " " * 60_000 + "b",
], ids=["cut-one-line-call", "opening-lines", "openings", "function", "no-angle-end", "direct", "spaces"])
def test_unfinished_protocol_text_takes_linear_time(text: str) -> None:
    started = time.thread_time()
    sanitize_user_visible_text(text)
    assert time.thread_time() - started < 0.5


@pytest.mark.parametrize(("text", "content"), [
    ("[TOOL_CALL] a [/TOOL_CALL] b\n[TOOL_CALL] c\n[/TOOL_CALL]\n正文", "正文"),
    ("[TOOL_CALL]\na\n[/TOOL_CALL]\n正文\n[TOOL_CALL] {\"cut\": 1", "正文\n[TOOL_CALL] {\"cut\": 1"),
    ("前<function>a<tool_call>b</function>中</tool_call>后", "前中</tool_call>后"),
    ("前<function>a<tool_call>b</tool_call>后", "前<function>a后"),
    ("前<tool_result>a", "前"),
    ("<a_b>x</a_b><c_d>y</C_D >\n正文", "正文"),
    ("前<memory-context>a", "前"),
])
def test_paired_and_cut_blocks_are_removed_as_before(text: str, content: str) -> None:
    assert sanitize_user_visible_text(text).content == content
