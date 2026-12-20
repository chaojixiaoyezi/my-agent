"""增量尾部 IR 历史投影测试：验证前缀未变时按尾部增量冻结与复制，并保持字节一致与写隔离。"""
from __future__ import annotations

import copy
import gc
import json
import tracemalloc
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_ir_history
from agent_py_agent.agent.agent_core.model.context_estimate_cache import ContextEstimateMemo
from agent_py_agent.agent.agent_core.tool_ir_history import (
    open_assistant_turn_ir,
    project_native_provider_messages,
    record_tool_call_ir,
)
from agent_py_agent.agent.agent_core.tool_model_generation import _native_provider_messages
from agent_py_agent.agent.backends import message_adapter
from agent_py_agent.agent.backends.anthropic_prompt_cache import (
    anthropic_messages_with_optional_cache,
)
from agent_py_agent.agent.backends.openai_chat import _openai_messages_from_native
from agent_py_agent.agent.backends.responses_wire import input_items
from agent_py_agent.agent.backends.tool_ir import (
    AssistantTurn,
    CompactionSummary,
    RuntimeFactsTurn,
    ToolCall,
    ToolResult,
    UserTurn,
)
from agent_py_agent.agent.common import hot_json
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests._tool_runtime_harness import make_test_protocol_snapshot

_SCHEMA_HASH = "sha256:" + ("a" * 64)


def _make_tool_pair(index: int) -> tuple[AssistantTurn, ToolResult]:
    assistant_text = (
        f"第 {index} 轮检查进展：正在核对模块 section-{index} 的结构化字段与上下文记录，"
        + ("长文本摘要片段-" * 36)
    )
    call = ToolCall(
        call_id=f"call-tail-{index}",
        tool_name="read_file",
        arguments={
            "path": f"src/pkg/module_{index}.py",
            "options": {
                "start_line": index * 10 + 1,
                "context_lines": 5,
                "tags": [f"batch-{index}", "history-check"],
            },
        },
        source_protocol="native",
        schema_hash=_SCHEMA_HASH,
        run_id="run-tail-bench",
        turn_id=f"turn-tail-{index}",
        attempt_id="attempt-tail-1",
    )
    output_text = (
        f"文件 src/pkg/module_{index}.py 读取结果：行号 {index * 10 + 1}..{index * 10 + 40}\n"
        + ("def process_record(item): return item.get('status', 'ok')\n" * 10)
    )
    turn = AssistantTurn(text=assistant_text, tool_calls=[call])
    result = ToolResult.succeeded(call, output_text)
    return turn, result


def _build_synthetic_history(message_count: int) -> list[object]:
    assert message_count >= 4 and message_count % 2 == 0
    history: list[object] = [
        UserTurn("请依次读取并核对各模块的状态实现。" + ("背景补充说明-" * 30)),
        RuntimeFactsTurn("workspace.state: clean" + ("；状态锚点" * 24), source="prompt.volatile"),
    ]
    pair_count = (message_count - 2) // 2
    for idx in range(pair_count):
        turn, result = _make_tool_pair(idx)
        history.append(turn)
        history.append(result)
    assert len(history) == message_count
    return history


def _append_two_messages(history: list[object], pair_index: int) -> None:
    turn, result = _make_tool_pair(pair_index)
    history.append(turn)
    history.append(result)


def _measure_two_turns(monkeypatch, base_count: int) -> dict[str, int]:
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE", OrderedDict(), raising=False)
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE_SIZES", {}, raising=False)
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE_BYTES", 0, raising=False)

    counts = {"freeze": 0, "deepcopy": 0}
    orig_freeze = tool_ir_history._freeze_projection_value
    orig_ir_deepcopy = tool_ir_history.deepcopy
    orig_adapter_deepcopy = message_adapter.deepcopy

    def counted_freeze(*args, **kwargs):
        counts["freeze"] += 1
        return orig_freeze(*args, **kwargs)

    def counted_ir_deepcopy(value, *args, **kwargs):
        counts["deepcopy"] += 1
        return orig_ir_deepcopy(value, *args, **kwargs)

    def counted_adapter_deepcopy(value, *args, **kwargs):
        counts["deepcopy"] += 1
        return orig_adapter_deepcopy(value, *args, **kwargs)

    monkeypatch.setattr(tool_ir_history, "_freeze_projection_value", counted_freeze)
    monkeypatch.setattr(tool_ir_history, "deepcopy", counted_ir_deepcopy)
    monkeypatch.setattr(message_adapter, "deepcopy", counted_adapter_deepcopy)
    monkeypatch.setattr(hot_json, "deepcopy", counted_adapter_deepcopy, raising=False)

    history = _build_synthetic_history(base_count)
    first_messages = project_native_provider_messages(history)
    assert len(first_messages) == base_count
    print("首轮历史条数、总字节、最大单条字节", base_count, tool_ir_history._PROJECTION_CACHE_BYTES,
          max(tool_ir_history._PROJECTION_CACHE_SIZES.values(), default=0))
    turn1_freeze = counts["freeze"]
    turn1_deepcopy = counts["deepcopy"]

    counts["freeze"] = 0
    counts["deepcopy"] = 0
    _append_two_messages(history, base_count)
    second_messages = project_native_provider_messages(history)
    assert len(second_messages) == base_count + 2
    return {
        "turn1_freeze": turn1_freeze,
        "turn1_deepcopy": turn1_deepcopy,
        "turn2_freeze": counts["freeze"],
        "turn2_deepcopy": counts["deepcopy"],
    }


def test_tail_append_freeze_and_deepcopy_counts_do_not_grow_with_history(monkeypatch):
    stats_200 = _measure_two_turns(monkeypatch, 200)
    stats_400 = _measure_two_turns(monkeypatch, 400)
    print("直接投影 200 / 400", stats_200, stats_400)

    assert stats_200["turn2_freeze"] <= stats_200["turn1_freeze"] * 0.10, stats_200
    assert stats_200["turn2_deepcopy"] <= stats_200["turn1_deepcopy"] * 0.10, stats_200
    assert stats_400["turn2_freeze"] <= stats_400["turn1_freeze"] * 0.05, stats_400
    assert stats_400["turn2_deepcopy"] <= stats_400["turn1_deepcopy"] * 0.05, stats_400

    # 历史从 200 条翻倍到 400 条，第二轮仅追加 2 条，冻结与深拷贝计数不随历史总长增长。
    assert abs(stats_400["turn2_freeze"] - stats_200["turn2_freeze"]) <= 5, (stats_200, stats_400)
    assert abs(stats_400["turn2_deepcopy"] - stats_200["turn2_deepcopy"]) <= 2, (stats_200, stats_400)


def _measure_native_provider_turn2_blocks_and_copies(monkeypatch, base_count: int) -> dict[str, int]:
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE", OrderedDict(), raising=False)
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE_SIZES", {}, raising=False)
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE_BYTES", 0, raising=False)

    prior = [
        {"role": "user", "content": [{"type": "text", "text": f"历史消息-{idx}-" + ("旧轮内容" * 30)}]}
        for idx in range(20)
    ]
    ir_count = base_count - len(prior)
    agent = SimpleNamespace(
        config=AgentConfig(auto_save_memory=False),
        backend=SimpleNamespace(name="fake", model_name="tail-test", context_window_tokens=128000),
    )
    params = SimpleNamespace(
        tool_protocol_snapshot=make_test_protocol_snapshot(source_protocol="native"),
        live_archive_state={},
        tool_ir_history=_build_synthetic_history(ir_count),
        tool_context=[],
        provider_history_messages=prior,
        task_attributes={},
        run_id="run-tail- bench",
        request_id="req-tail",
        session_id="sess-tail",
    )

    copy_calls = 0
    orig_ir_deepcopy = tool_ir_history.deepcopy
    orig_adapter_deepcopy = message_adapter.deepcopy

    def counted_ir_copy(value, *args, **kwargs):
        nonlocal copy_calls
        copy_calls += 1
        return orig_ir_deepcopy(value, *args, **kwargs)

    def counted_adapter_copy(value, *args, **kwargs):
        nonlocal copy_calls
        copy_calls += 1
        return orig_adapter_deepcopy(value, *args, **kwargs)

    monkeypatch.setattr(tool_ir_history, "deepcopy", counted_ir_copy)
    monkeypatch.setattr(message_adapter, "deepcopy", counted_adapter_copy)
    monkeypatch.setattr(hot_json, "deepcopy", counted_adapter_copy, raising=False)

    gc.collect()
    tracemalloc.start()
    try:
        snap0 = tracemalloc.take_snapshot()
        first = _native_provider_messages(agent, params)
        assert first is not None and len(first) == base_count
        snap1 = tracemalloc.take_snapshot()
        turn1_blocks = sum(stat.count_diff for stat in snap1.compare_to(snap0, "filename") if stat.count_diff > 0)
        turn1_copies = copy_calls

        copy_calls = 0
        turn, result = _make_tool_pair(base_count + 1)
        open_assistant_turn_ir(params, tool_rounds=base_count + 1, response_text=turn.text)
        record_tool_call_ir(params, tool_rounds=base_count + 1, call=turn.tool_calls[0], result=result)

        snap2_before = tracemalloc.take_snapshot()
        second = _native_provider_messages(agent, params)
        assert second is not None and len(second) == base_count + 2
        snap2_after = tracemalloc.take_snapshot()
        turn2_blocks = sum(
            stat.count_diff for stat in snap2_after.compare_to(snap2_before, "filename") if stat.count_diff > 0
        )
        turn2_copies = copy_calls
    finally:
        tracemalloc.stop()

    del first, second
    return {
        "turn1_blocks": turn1_blocks,
        "turn2_blocks": turn2_blocks,
        "turn1_copies": turn1_copies,
        "turn2_copies": turn2_copies,
    }


def test_native_provider_messages_tail_append_allocations_do_not_grow_with_history(monkeypatch):
    res_200 = _measure_native_provider_turn2_blocks_and_copies(monkeypatch, 200)
    res_400 = _measure_native_provider_turn2_blocks_and_copies(monkeypatch, 400)
    print("原生发送 200 / 400", res_200, res_400)

    assert res_200["turn2_copies"] <= res_200["turn1_copies"] * 0.10, res_200
    assert res_400["turn2_copies"] <= res_400["turn1_copies"] * 0.05, res_400
    assert abs(res_400["turn2_copies"] - res_200["turn2_copies"]) <= 2, (res_200, res_400)

    assert res_200["turn2_blocks"] <= res_200["turn1_blocks"] * 0.15, res_200
    assert res_400["turn2_blocks"] <= res_400["turn1_blocks"] * 0.10, res_400
    assert res_400["turn2_blocks"] <= res_200["turn2_blocks"] * 1.5 + 40, (res_200, res_400)


def test_tail_projection_json_matches_full_reference_byte_for_byte():
    prior = [
        {"role": "user", "content": [{"type": "text", "text": "前序历史回合提问"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "前序历史回合答复"}]},
    ]
    history = _build_synthetic_history(198)

    turn1 = project_native_provider_messages(history, prior_messages=prior)
    ref1 = message_adapter.project_native_history_messages(copy.deepcopy(history), copy.deepcopy(prior))
    assert json.dumps(turn1, ensure_ascii=False) == json.dumps(ref1, ensure_ascii=False)

    _append_two_messages(history, 200)
    turn2 = project_native_provider_messages(history, prior_messages=prior)
    ref2 = message_adapter.project_native_history_messages(copy.deepcopy(history), copy.deepcopy(prior))
    assert json.dumps(turn2, ensure_ascii=False) == json.dumps(ref2, ensure_ascii=False)

    history.append(UserTurn("用户在运行期间补充的插话内容"))
    _append_two_messages(history, 201)
    turn3 = project_native_provider_messages(history, prior_messages=prior)
    ref3 = message_adapter.project_native_history_messages(copy.deepcopy(history), copy.deepcopy(prior))
    assert json.dumps(turn3, ensure_ascii=False) == json.dumps(ref3, ensure_ascii=False)


def test_tail_projection_isolates_in_place_message_mutations_from_next_turn_and_ir():
    prior = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "初始历史文本"}],
        }
    ]
    history = _build_synthetic_history(200)
    _ = project_native_provider_messages(history, prior_messages=prior)

    _append_two_messages(history, 200)
    ir_snapshot_turn2 = copy.deepcopy(history)
    prior_snapshot = copy.deepcopy(prior)

    turn2_messages = project_native_provider_messages(history, prior_messages=prior)

    # 改写第二轮返回的消息：同时覆盖历史前缀（含 prior、前序工具轮）与本轮新增尾部，涵盖文本、工具参数字典与嵌套列表。
    turn2_messages[0]["content"][0]["text"] = "篡改后的前序文本"
    turn2_messages[0]["content"].append({"type": "text", "text": "额外注入的嵌套块"})
    turn2_messages[1]["content"][0]["text"] = "篡改后的首轮用户文本"

    prefix_assistant = turn2_messages[3]
    assert prefix_assistant["role"] == "assistant"
    prefix_assistant["content"][0]["text"] = "篡改后的前缀助手文本"
    prefix_assistant["content"][1]["input"]["path"] = "tampered/prefix.py"
    prefix_assistant["content"][1]["input"]["options"]["context_lines"] = 9999
    prefix_assistant["content"][1]["input"]["options"]["tags"].append("tampered-prefix-tag")

    tail_assistant = turn2_messages[-2]
    assert tail_assistant["role"] == "assistant"
    tail_assistant["content"][0]["text"] = "篡改后的尾部助手文本"
    tail_assistant["content"][1]["input"]["path"] = "tampered/tail.py"
    tail_assistant["content"][1]["input"]["options"]["tags"].append("tampered-tail-tag")
    turn2_messages[-1]["content"][0]["content"] = "篡改后的尾部工具结果"
    turn2_messages[-1]["content"].append({"type": "text", "text": "尾部结果列表追加项"})

    # 原始 IR 与 prior 不受任何影响。
    assert history == ir_snapshot_turn2
    assert prior == prior_snapshot

    # 第三轮继续追加 2 条并投影，结果必须与未受污染的全量参考投影逐字节一致。
    _append_two_messages(history, 201)
    turn3_messages = project_native_provider_messages(history, prior_messages=prior)
    expected_turn3 = message_adapter.project_native_history_messages(copy.deepcopy(history), copy.deepcopy(prior))
    assert json.dumps(turn3_messages, ensure_ascii=False) == json.dumps(expected_turn3, ensure_ascii=False)


@pytest.fixture
def isolated_projection_cache(monkeypatch):
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE", OrderedDict())
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE_SIZES", {})
    monkeypatch.setattr(tool_ir_history, "_PROJECTION_CACHE_BYTES", 0)
    return tool_ir_history._PROJECTION_CACHE


def _wire_bytes(messages):
    from agent_py_agent.agent.backends.wire_contract import repair_native_messages

    rows = repair_native_messages(messages)
    anthropic, _ = anthropic_messages_with_optional_cache(
        prompt="继续", messages=rows, tools=[], cache_enabled=True,
    )
    chat = _openai_messages_from_native(rows, initial_user_prompt="继续")
    responses = input_items("继续", rows, "", "fixture")
    return tuple(json.dumps(value, ensure_ascii=False).encode() for value in (messages, anthropic, chat, responses))


@pytest.mark.parametrize("copy_prior", [True, False])
def test_retained_prefix_isolated_across_extensions(isolated_projection_cache, copy_prior):
    history = _build_synthetic_history(200)
    prior = [{"role": "user", "content": [{"type": "text", "text": "上一轮"}]}]
    first = project_native_provider_messages(history, prior_messages=prior, copy_prior=copy_prior)
    before = _wire_bytes(first)
    _append_two_messages(history, 200)
    reference = message_adapter.project_native_history_messages(copy.deepcopy(history), prior)
    second = project_native_provider_messages(history, prior_messages=prior, copy_prior=copy_prior)
    assert _wire_bytes(second) == _wire_bytes(reference)
    if copy_prior:
        second[0]["content"][0]["text"] = "改写旧消息"
    else:
        assert second[0] is prior[0]
    # 索引取得的副本可改，或者共享的嵌套节点明确拒绝写入。
    block = second[3]["content"][1]
    try:
        block["input"]["options"]["tags"].append("新标签")
    except TypeError:
        assert block == reference[3]["content"][1]
    assert _wire_bytes(first) == before
    assert _wire_bytes(project_native_provider_messages(history, prior_messages=prior)) == _wire_bytes(reference)
    assert _wire_bytes(message_adapter.project_native_history_messages(history, prior)) == _wire_bytes(reference)


def test_publication_keeps_both_readers_and_cache_isolated(isolated_projection_cache):
    history = _build_synthetic_history(200)
    prefix = history[:32]
    first = project_native_provider_messages(prefix)
    saved = next(iter(isolated_projection_cache.values()))
    expected = message_adapter.project_native_history_messages(copy.deepcopy(prefix))
    second = project_native_provider_messages(history[:34])
    # 迭代和下标都不能将共享的可写容器泄漏给消费者。
    block = next(iter(second))["content"][0]
    try:
        block["text"] = "上游临时改写"
    except TypeError:
        assert block["text"] == expected[0]["content"][0]["text"]
    assert first == expected
    assert saved.entry_bytes == tool_ir_history._projection_entry_bytes(saved.key, saved)
    assert project_native_provider_messages(prefix, copy_prior=False) == expected


@pytest.mark.parametrize("use_memo", [False, True])
def test_concurrent_projection_and_extension_match_single_thread(isolated_projection_cache, use_memo):
    history = _build_synthetic_history(200)
    memo = ContextEstimateMemo() if use_memo else None
    # 同一组真实 IR、相同的共享前缀，既读已有版本又并发发表不同长度的尾部。
    versions = [history[:end] for end in (24, 26, 30, 32)]
    reference = [message_adapter.project_native_history_messages(copy.deepcopy(rows)) for rows in versions]
    first = project_native_provider_messages(versions[0], memo=memo)
    assert isolated_projection_cache
    start = Barrier(8)

    def project(worker):
        start.wait()
        results = []
        for step in range(8):
            index = (worker + step) % len(versions)
            messages = project_native_provider_messages(
                versions[index], copy_prior=worker % 2 == 0, memo=memo,
            )
            assert messages == reference[index]
            results.append((index, messages))
        return results

    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        outputs = list(pool.map(project, range(start.parties)))
    for batch in outputs:
        for index, messages in batch:
            assert messages == reference[index]
    assert first == reference[0]
    assert sum(tool_ir_history._PROJECTION_CACHE_SIZES.values()) == tool_ir_history._PROJECTION_CACHE_BYTES


@pytest.mark.parametrize("use_memo", [False, True])
def test_combined_projection_over_single_entry_budget_is_not_retained(isolated_projection_cache, use_memo):
    # 每条单独冻结均未超限，合在一起才跨过单条缓存预算。
    history = [UserTurn(letter * (140 * 1024)) for letter in ("a", "b")]
    memo = ContextEstimateMemo() if use_memo else None
    projected = project_native_provider_messages(history, memo=memo)
    assert projected == message_adapter.project_native_history_messages(history)
    assert not isolated_projection_cache
    assert not tool_ir_history._PROJECTION_CACHE_SIZES
    assert tool_ir_history._PROJECTION_CACHE_BYTES == 0
    if memo is not None:
        assert memo.ir_projection() is None


def test_replaced_tail_charged_only_for_retained_bytes(isolated_projection_cache):
    memo = ContextEstimateMemo()
    history = [UserTurn("保留前缀"), RuntimeFactsTurn("a" * 65536)]
    project_native_provider_messages(history, memo=memo)
    previous = memo.ir_projection()
    for length in (4096, 32768, 8192):
        history[-1] = RuntimeFactsTurn("b" * length)
        assert project_native_provider_messages(history, memo=memo) == message_adapter.project_native_history_messages(history)
        entry = memo.ir_projection()
        actual = tool_ir_history._projection_entry_bytes(entry.key, entry)
        assert entry.entry_bytes == actual
        assert isolated_projection_cache[entry.key] is entry
        assert tool_ir_history._PROJECTION_CACHE_SIZES[entry.key] == actual
        assert (actual < previous.entry_bytes) == (length < len(previous.ir_snapshots[-1].text))
        previous = entry


def test_readonly_messages_keep_token_and_diagnostic_cache_keys(isolated_projection_cache):
    from agent_py_agent.agent.backends.cache_diagnostics import _strict_json_cache_key
    from agent_py_agent.agent.memory_archive import tokens

    history = _build_synthetic_history(200)
    project_native_provider_messages(history)
    expected = message_adapter.project_native_history_messages(history)
    for copy_prior in (True, False):
        result = project_native_provider_messages(history, copy_prior=copy_prior)
        for row, original in zip(result, expected, strict=True):
            assert _strict_json_cache_key(row) == _strict_json_cache_key(original)
            assert tokens._item_length_fingerprint(row) == tokens._item_length_fingerprint(original)
        assert tokens._composed_lengths(result) == tokens._composed_lengths(expected)
        assert tokens.estimate_tokens({"messages": result}) == tokens.estimate_tokens({"messages": expected})


def test_sender_detaches_only_the_indexed_row(isolated_projection_cache):
    history = _build_synthetic_history(200)
    first = project_native_provider_messages(history)
    _append_two_messages(history, 200)
    second = project_native_provider_messages(history)
    shared = list(second)
    _wire_bytes(second)
    assert all(a is b for a, b in zip(shared, second, strict=True))
    second[2]["content"][1]["input"]["options"]["tags"].append("修改这一条")
    assert [i for i, (a, b) in enumerate(zip(shared, second, strict=True)) if a is not b] == [2]
    assert second[2] != first[2]
    assert project_native_provider_messages(history)[2] == first[2]


def test_uncacheable_readonly_tool_inputs_do_not_alias_ir(isolated_projection_cache):
    history = _build_synthetic_history(200)
    # 单条工具轮本身就超限，不能让适配器浅拷工具参数时泄漏嵌套容器。
    history[2].tool_calls[0].arguments["large"] = "a" * (256 * 1024)
    expected = copy.deepcopy(history)
    first = project_native_provider_messages(history, copy_prior=False)
    second = project_native_provider_messages(history, copy_prior=False)
    tags = second[2]["content"][1]["input"]["options"]["tags"]
    try:
        tags.append("只改本次返回")
    except TypeError:
        assert tags == expected[2].tool_calls[0].arguments["options"]["tags"]
    assert history == expected
    assert first == message_adapter.project_native_history_messages(expected)


def test_reuse_across_complete_turns_respects_compaction_and_global_pairing(isolated_projection_cache):
    history = _build_synthetic_history(400)
    memo = ContextEstimateMemo()
    prior = [{"role": "user", "content": "历史"}]

    def check_wire():
        projected = project_native_provider_messages(history, prior_messages=prior, memo=memo)
        assert _wire_bytes(projected) == _wire_bytes(message_adapter.project_native_history_messages(history, prior))
        assert all(entry.entry_bytes <= 256 * 1024 for entry in isolated_projection_cache.values())
        assert memo.ir_projection() is None or memo.ir_projection().entry_bytes <= 256 * 1024
        assert sum(tool_ir_history._PROJECTION_CACHE_SIZES.values()) == tool_ir_history._PROJECTION_CACHE_BYTES
        assert tool_ir_history._PROJECTION_CACHE_BYTES <= 2 * 1024 * 1024

    check_wire()
    # 两处回执互换，跨界匹配才能决定是否补桩。后置的 applied 摘要必须越过 prior。
    history[3], history[-1] = history[-1], history[3]
    check_wire()
    history[3], history[-1] = history[-1], history[3]
    history.append(CompactionSummary("摘要", source="applied_compact"))
    check_wire()
