"""三宿主完整链：摘要期间不再驻留旧请求的完整原生历史（约 4.2M 字符），摘要覆盖与首业务请求保持完整。"""
from __future__ import annotations

import gc
import json
import linecache
import threading
import tracemalloc

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation import background_execution, compact, compact_request_budget
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.agent.settings.defaults import effective_max_output_tokens
from agent_py_agent.tests.test_background_compact_recovery import _background
from agent_py_agent.tests.test_gateway_model_adoption import actual_request
from agent_py_agent.tests.test_subagent_compact_recovery import _child

COUNT = 128
BODY_SIZE = 32_768
TASKS = {"child": "核对材料并给出结论", "gateway": "请整理当前资料并给出下一步建议", "background": "继续核对本轮资料"}


# LLM: 只追加到 tmp_path 的真实 canonical JSONL，不走宿主写入口；与 2a 基线同一形状（128 行、约 4.2M 字符）。
# 函数用途: 给线程写入一段必然触发压缩的长历史，返回全部消息 ID。
def _seed_history(store, thread_id: str) -> list[str]:
    path = store.storage.message_path(thread_id)
    ids = []
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            ids.extend(json.loads(line)["message_id"] for line in handle)
    with path.open("a", encoding="utf-8") as handle:
        for index in range(COUNT):
            message_id = f"host-history-{index:03d}"
            ids.append(message_id)
            handle.write(json.dumps({
                "message_id": message_id, "thread_id": thread_id,
                "role": "user" if index % 2 == 0 else "assistant",
                "content": f"原文{index}:" + "x" * BODY_SIZE + f":结束{index}",
                "metadata": {"conversation_request_id": f"prior-{index // 2}"},
            }, ensure_ascii=False) + "\n")
    return ids


# 函数用途: 列出 Thread 引导帧（启动后、进入 run 之前）的源码行，供驻留统计扣除解释器线程簿记。
def _thread_bootstrap_lines() -> frozenset[tuple[str, int]]:
    codes = [threading.Thread._bootstrap.__code__, threading.Thread._bootstrap_inner.__code__,
             threading.Thread._set_ident.__code__]
    return frozenset((code.co_filename, line) for code in codes
                     for _start, _end, line in code.co_lines() if line is not None)


_THREAD_BOOTSTRAP_LINES = _thread_bootstrap_lines()


# LLM: 解释器自己的字符串驻留表（sys.intern）在测量窗口内扩容时会一次性分配数 MB，与被测链路是否驻留旧历史无关；
#   是否恰好在窗口内扩容取决于同一进程此前导入与运行过的测试（2026-09-27 全仓分片里技能扫描的 pathlib 驻留路径片段
#   触发了一次 3.84MB 的扩容）。只扣除“由调用 sys.intern 的那一行分配”的记录，其余一律照算。
#   同一扩容也会由窗口内首次导入的模块装载代码触发（单文件运行时 Gateway 链懒导入 multiprocess_active_input，
#   dataclass 生成方法的那行 exec 同样分配 3.84MB），所以只再扣除 importlib 装载帧与 dataclasses 生成方法的 exec 行；
#   单帧即可判定，不加深 tracemalloc 栈（加深会让三宿主用例慢到超时），请求期分配一律照算。
#   自由线程 CPython（3.14t）给每个新线程分配一张按进程内堆类型总数定长的本线程引用计数表，在 Thread 引导帧
#   （_bootstrap_inner → _set_ident）首次触碰堆类型时一次分配：单文件约 0.5 MiB/线程，CI 整套慢测进程约 2 MiB/线程。
#   进程级单例线程（mcp-borrow-release、runtime-deadline 等）恰在本窗口懒启动时这块簿记会被算进来，与旧历史无关，
#   所以只再扣除 Thread 自身引导帧上的分配；线程实际运行（run 及其调用）的分配照算。
# 函数用途: 统计摘要入口仍驻留、且属于被测链路的内存字节数。
def _run_owned_bytes(snapshot: tracemalloc.Snapshot) -> int:
    total = 0
    for trace in snapshot.traces:
        frame = trace.traceback[-1]
        if (frame.filename, frame.lineno) in _THREAD_BOOTSTRAP_LINES:
            continue
        if "sys.intern(" in linecache.getline(frame.filename, frame.lineno):
            continue
        if frame.filename.startswith("<frozen importlib.") or (
                frame.filename.endswith("dataclasses.py") and "exec(" in linecache.getline(frame.filename, frame.lineno)):
            continue
        total += trace.size
    return total


# LLM: 只观测，不改变摘要结果：摘要辅助回复固定，业务 HTTP 只回一句完成并记录是否带当前任务。
# 函数用途: 在第一次进入摘要时记录驻留内存与旧历史是否已解绑，并替换网络端。
def _instrument(monkeypatch, host: str) -> dict:
    facts = {"entry_bytes": None, "released": None, "business": 0, "task_in_payload": False}
    original_summarize = compact._summarize

    def summarize(*args, **kwargs):
        if facts["entry_bytes"] is None:
            facts["entry_bytes"] = _run_owned_bytes(tracemalloc.take_snapshot())
            current = _HOST.get()
            recovery = getattr(current, "compact_recovery", current)
            facts["released"] = recovery.render_params.provider_history_messages == []
        return original_summarize(*args, **kwargs)

    def auxiliary(_request):
        return ModelResponse(text="已完整核对原始材料，保留任务要求与来源。", backend="fake")

    def send(request):
        facts["business"] += 1
        facts["task_in_payload"] = TASKS[host] in json.dumps(request.payload, ensure_ascii=False)
        if "system" in request.payload:
            return {"content": [{"type": "text", "text": "材料核对完成。"}], "stop_reason": "end_turn"}
        return {"choices": [{"message": {"content": "材料核对完成。"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(compact, "_summarize", summarize)
    monkeypatch.setattr(compact_request_budget, "generate_auxiliary_model_response", auxiliary)
    monkeypatch.setattr(http, "post_json", send)
    return facts


# LLM: 三宿主原入口，与 2a 基线相同；返回 (agent, thread_id, 运行一次并判定成功的函数)。
# 函数用途: 准备 child 宿主。
def _child_host(tmp_path):
    agent, task = _child(tmp_path, backend="anthropic_compatible", tools=False)
    return agent, task.agent_thread_id, lambda: agent.run_subagent(task.id, dry_run=False, probe=False).ok


# 函数用途: 准备 Gateway 宿主。
def _gateway_host(tmp_path):
    fixture = actual_request(tmp_path, mode="disabled", original_window=40_000)
    return (fixture.agent, fixture.thread_id,
            lambda: request_execution._run_gateway_ask(fixture.context).response == "材料核对完成。")


# 函数用途: 准备后台宿主；后台请求只认所选模型档案，40k 窗口由档案声明。
def _background_host(tmp_path):
    agent, _store, thread, request, execution, sink = _background(
        tmp_path, backend="anthropic_compatible", detached=False, window=40_000)

    def run() -> bool:
        result = background_execution.run_background_turn_with_compact(
            execution, thread, request, user_prompt=TASKS["background"], continuation_injection=[],
            proactive_delivery_available=False, activity_sink=sink)
        return result.runtime_status == "ok" and result.model_response == "材料核对完成。"

    return agent, thread.thread_id, run


_HOSTS = {"child": _child_host, "gateway": _gateway_host, "background": _background_host}


# LLM: 与 2a 基线同一窗口配置（40k、50% 触发），只在 tracemalloc 期间运行一次真实链路。
# 函数用途: 按宿主运行完整 prepare→Compact→首业务请求，返回线程 ID、种子 ID、是否成功与观测事实。
def _run_host(tmp_path, monkeypatch, host: str):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "my-agent-home"))
    agent, thread_id, run = _HOSTS[host](tmp_path)
    agent.config.model_context_window_tokens = 40_000
    agent.backend.context_window_tokens = 40_000
    agent.config.memory_compact_trigger_percent = 50
    agent.config.max_tokens = 1024
    # 构造后才缩窗口与输出上限：按同一公式重算后端的实际发送值，与生产中按该配置构造的后端一致。
    agent.backend.max_tokens = effective_max_output_tokens(agent.config)
    ids = _seed_history(agent.conversation_store, thread_id)
    if host == "gateway":
        from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger

        # 直接写canonical的夹具须先经原有界投影追平；此处不属于摘要驻留测量窗口。
        ledger = GatewayHistoryLedger(agent.conversation_store)
        for _ in range(128):
            with ledger.connection() as connection:
                ready = ledger.catch_up(connection, thread_id)
            if ready:
                break
        else:
            pytest.fail("Gateway history projection did not catch up within bounded fixture preparation")
    facts = _instrument(monkeypatch, host)
    gc.collect()
    tracemalloc.start()
    try:
        ok = run()
    finally:
        tracemalloc.stop()
    return agent, thread_id, ids, ok, facts


@pytest.mark.slow
@pytest.mark.parametrize("host", ["gateway", "child", "background"])
def test_summary_phase_does_not_hold_old_request_history(tmp_path, monkeypatch, host):
    agent, thread_id, ids, ok, facts = _run_host(tmp_path, monkeypatch, host)
    body_chars = COUNT * BODY_SIZE
    # 解绑前三宿主摘要入口驻留 8.9–10.2MB（旧历史约 8.4MB）；解绑后低于一份历史正文的四分之三。
    assert facts["released"] is True, "进入摘要时原参数的旧历史已解绑"
    assert facts["entry_bytes"] is not None and facts["entry_bytes"] < body_chars * 3 // 4
    if host == "background":
        # 有种子时后台不再保留最近消息正文（原约 1.32MB）：摘要入口从约 2.48MB 降到约 1.15MB。
        assert facts["entry_bytes"] < body_chars * 3 // 8
    thread = agent.conversation_store.threads.require(thread_id)
    chain = committed_compact_checkpoint_chain(agent, thread)
    assert ok and thread.compact_generation == 1
    assert len(chain) == 1 and chain[0]["source_message_ids"] == ids, "摘要仍逐条覆盖全部历史"
    assert facts["business"] == 1 and facts["task_in_payload"]
