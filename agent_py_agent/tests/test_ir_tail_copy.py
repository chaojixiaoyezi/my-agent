"""增量尾部 IR 历史投影测试：验证前缀未变时按尾部增量冻结与复制，并保持字节一致与写隔离。"""
from __future__ import annotations

import copy
import gc
import json
import tracemalloc
from collections import OrderedDict
from types import SimpleNamespace

from agent_py_agent.agent.agent_core import tool_ir_history
from agent_py_agent.agent.agent_core.tool_ir_history import (
    open_assistant_turn_ir,
    project_native_provider_messages,
    record_tool_call_ir,
)
from agent_py_agent.agent.agent_core.tool_model_generation import _native_provider_messages
from agent_py_agent.agent.backends import message_adapter
from agent_py_agent.agent.backends.tool_ir import (
    AssistantTurn,
    RuntimeFactsTurn,
    ToolCall,
    ToolResult,
    UserTurn,
)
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

    history = _build_synthetic_history(base_count)
    first_messages = project_native_provider_messages(history)
    assert len(first_messages) == base_count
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
