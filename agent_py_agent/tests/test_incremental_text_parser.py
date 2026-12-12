"""统一增量文本工具解析器测试（R0 #89）。

核心不变量：
1. 同一段文本，任意 chunk 切分与 one-shot 的解析结果完全一致
   （abort 判定 / 可见文本 / 第一个完整块）。
2. 流式与全文对"未闭合 open 数 > 1 → 整轮拒绝"对齐（好块也不执行）。
3. UI（filter 转发）永不出现块体原文与半截 marker（J-4）。
4. J-6 常量接线：未闭合块体上限 / 响应总量 / 块数上限。
5. G5（2026-08-10 用户裁决）：任何协议错误 → 整轮零执行——未闭合、截断/
   JSON 损坏、fence 包裹、超限，任一出现即「不完整响应」，本响应所有 text
   calls 都没有执行权（J.5 terminal 语义扩展到所有协议错误；不再有安全
   前缀，坏块之前的完整好块也不执行）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.tool_stream import (
    LongToolContentStreamAbort,
    MalformedToolProtocolStreamAbort,
    ToolBoundaryChunkFilter,
)
from agent_py_agent.agent.backends.text_protocol_parser import (
    MAX_BLOCK_CHARS,
    MAX_RESPONSE_CHARS,
    MAX_TEXT_CALL_COUNT,
    MAX_UNCLOSED_OPEN_MARKER_COUNT,
    scan_text_blocks,
)
from agent_py_agent.agent.backends.tool_protocol_adapter import (
    ProviderToolCallRequest,
)
from agent_py_agent.agent.tooling.models import (
    EffectResolverPolicy,
    ToolAvailability,
    ToolModelSpec,
    ToolRuntime,
    ToolRuntimePolicy,
    ToolRuntimeSnapshot,
)
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolProtocolSnapshot,
)


def _block(payload: dict) -> str:
    return "[TOOL_CALL]" + json.dumps(payload, ensure_ascii=False) + "[/TOOL_CALL]"


READ_A = {"tool": "read_file", "path": "a.txt"}
READ_B = {"tool": "read_file", "path": "b.txt"}
WRITE_MARKER_TEXT = {
    "tool": "write_file",
    "path": "r.md",
    "content": "正文 [/TOOL_CALL] 只是文本",
}

_INVARIANT_CASES = [
    "纯 prose 回复。",
    "先看一下。\n" + _block(READ_A) + "\n收尾。",
    "第一步：\n" + _block(READ_A) + "\n第二步：\n" + _block(READ_B) + "\n以上完成。",
    "prose 前缀\n" + _block(READ_A) + "\n中间 prose\n" + _block(READ_B) + "\n尾部 prose",
    _block(READ_A) + " 未闭合块继续写..." + _block(READ_B),
    _block(READ_A) + "[TOOL_CALL]" + json.dumps(READ_B, ensure_ascii=False),
    _block(WRITE_MARKER_TEXT),
    "```\n" + _block(READ_A) + "\n```",
    _block(READ_A) + " 好块后坏 JSON 块：[TOOL_CALL]{bad[/TOOL_CALL]\n" + _block(READ_B),
    "两个未闭合（好块也不执行）：" + _block(READ_A) + "[TOOL_CALL]" + json.dumps(READ_B, ensure_ascii=False) + "[TOOL_CALL]" + json.dumps(READ_A, ensure_ascii=False),
    _block(READ_A) + "\nTOOL_PROTOCOL_LINE\n" * 5,
]


def _runtime_snapshot() -> ToolRuntimeSnapshot:
    model_spec = ToolModelSpec(
        name="run_command",
        description="运行一个命令",
        input_schema={
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    )
    return ToolRuntimeSnapshot(
        run_id="run-1",
        runtimes=(
            ToolRuntime(
                model_spec=model_spec,
                runtime_policy=ToolRuntimePolicy(EffectResolverPolicy("mutating")),
                handler=object(),
                availability=ToolAvailability.ready(),
            ),
        ),
        available_tool_names=frozenset({"run_command"}),
        unavailable_tools=(),
        allowed_tools=None,
    )


def _request(response: object) -> ProviderToolCallRequest:
    return ProviderToolCallRequest(
        response=response,
        protocol=ToolProtocolSnapshot(
            run_id="run-1",
            source_protocol="text",
            capability=ProviderToolCapability(
                provider="test",
                endpoint="local://test",
                model="fake",
                stream=False,
                native_supported=False,
                evidence="test_contract",
            ),
        ),
        runtime_snapshot=_runtime_snapshot(),
        turn_id="turn-1",
        attempt_id="attempt-1",
    )


def _run_filter(chunks: list[str]):
    forwarded: list[str] = []
    boundary = ToolBoundaryChunkFilter(forwarded.append)
    aborted = False
    try:
        for chunk in chunks:
            boundary(chunk)
        boundary.finish()
    except (MalformedToolProtocolStreamAbort, LongToolContentStreamAbort):
        aborted = True
    return aborted, "".join(forwarded), boundary.cut_index


def test_scan_text_blocks_good_and_bad_blocks_coexist() -> None:
    text = (
        _block(READ_A)
        + "\n"
        + "```\n"
        + _block(READ_B)
        + "\n```\n"
        + _block(WRITE_MARKER_TEXT)
    )
    scan = scan_text_blocks(text)

    assert [b.payload["path"] for b in scan.blocks if b.payload is not None] == [
        "a.txt", "r.md",
    ]
    assert scan.unclosed_count == 0
    assert any(
        "Markdown fences" in (b.error or "") for b in scan.blocks
    ), [b.error for b in scan.blocks]


def test_scan_text_blocks_counts_unclosed_opens() -> None:
    text = (
        '[TOOL_CALL]{"tool":"read_file","path":"a.txt"}'
        '[TOOL_CALL]{"tool":"read_file","path":"b.txt"}'
    )
    scan = scan_text_blocks(text)

    assert scan.unclosed_count == 2
    assert scan.payloads == []
    assert [b.error for b in scan.blocks] == ["text tool block is not closed"] * 2


def test_scan_text_blocks_accepts_close_marker_inside_closed_json_string() -> None:
    # 字符串值里的 [/TOOL_CALL] 是合法内容（写文件内容高频），块仍完整闭合。
    text = _block(WRITE_MARKER_TEXT)
    scan = scan_text_blocks(text)

    assert len(scan.payloads) == 1
    assert scan.payloads[0]["content"] == "正文 [/TOOL_CALL] 只是文本"
    assert scan.unclosed_count == 0


def test_scan_text_blocks_plain_prose_is_not_violation() -> None:
    scan = scan_text_blocks("目录里暂时没有文件。")

    assert scan.payloads == []
    assert scan.errors == []
    assert scan.unclosed_count == 0


def test_scan_text_blocks_empty_body_is_unclosed() -> None:
    # 空 body 的 [/TOOL_CALL] 前不是完整 JSON → 不算闭合 → 坏块不执行。
    scan = scan_text_blocks("[TOOL_CALL][/TOOL_CALL]")

    assert scan.payloads == []
    assert scan.errors == ["text tool block is not closed"]


def test_filter_visible_and_cut_are_chunk_split_invariant() -> None:
    # 核心等价性：任意 chunk 切分与 one-shot 的 aborted / 可见文本 /
    # 第一个完整块完全相同。
    for text in _INVARIANT_CASES:
        expected = _run_filter([text])
        assert _run_filter(list(text)) == expected, text
        assert _run_filter([text[i : i + 3] for i in range(0, len(text), 3)]) == expected, text
        assert _run_filter([text[i : i + 7] for i in range(0, len(text), 7)]) == expected, text


def test_filter_visible_text_never_contains_protocol_markers() -> None:
    # J-4：UI 转发永不出现块体原文与半截 marker。
    for text in _INVARIANT_CASES:
        _aborted, visible, _cut = _run_filter([text])
        assert "[TOOL_CALL]" not in visible, text
        assert "[/TOOL_CALL]" not in visible, text
        assert "TOOL_CALL" not in visible, text


def test_filter_cut_matches_scan_first_complete_block() -> None:
    # filter 的完整块（执行契约）与统一 parser 的第一个好块严格一致。
    text = "先看一下。\n" + _block(READ_A) + "\n" + _block(READ_B)
    boundary = ToolBoundaryChunkFilter(None)
    boundary(text)
    boundary.finish()

    scan = scan_text_blocks(text)
    first = scan.blocks[0]
    assert boundary.cut_index == first.close_index + len("[/TOOL_CALL]")
    assert boundary._text[first.open_index : boundary.cut_index] == _block(READ_A).strip()


def test_bypass_forwards_all_and_never_aborts() -> None:
    # native 直通：正文全量转发，长写内容/伪 marker 都不触发 text 协议中止
    # （native 裁决归 _native_prose_violation）。
    forwarded: list[str] = []
    boundary = ToolBoundaryChunkFilter(
        forwarded.append, max_inline_content_chars=12, bypass=True
    )
    chunks = ['[TOOL_CALL]\n{"tool":"write_file","path":"x.txt","content":"', "A" * 1000]
    for chunk in chunks:
        boundary(chunk)
    boundary.finish()

    # 校验收到的实际原文与分块；native 不需要另存整段响应作为对照。
    assert forwarded == chunks
    assert not boundary.cut_detected
    assert boundary.cut_index is None
