from __future__ import annotations

import os
import shlex
import threading
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.adapter.manager import _render_gateway_progress
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
from agent_py_agent.agent.tooling.executor import ToolExecutor, ToolExecutorRequest
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.tests.gateway_projections import public_progress
from agent_py_agent.tests.test_plugin_event_gateway import event_warning_log, gateway
from agent_py_agent.tests.test_plugin_event_runtime import _params
from agent_py_agent.tests.test_tool_runtime_unification import _call, _CountingTool, _snapshot

_FIXTURES = (gateway, event_warning_log)


# LLM: 测试 handler 不产生任何输出，等待唯一执行器的真实心跳；不替被测代码发事件。
# 类用途: 在测试中稳定模拟长时间无输出和异常工具。
class SilentTool(_CountingTool):
    def __init__(self, pulse: threading.Event, *, raises: bool = False):
        super().__init__()
        self.pulse = pulse
        self.raises = raises

    def execute(self, params):
        self.executions += 1
        assert self.pulse.wait(2), "真实 handler 没有收到执行器心跳"
        if self.raises:
            raise RuntimeError("test handler failure")
        return ToolHandlerOutcome(self.model_spec.name, True, "完整最终结果")


@pytest.mark.parametrize("raises", [False, True])
def test_executor_refreshes_silent_handler_and_stops_before_return(tmp_path, raises):
    pulse = threading.Event()
    tool = SilentTool(pulse, raises=raises)
    events = []

    def progress(event):
        events.append(event)
        pulse.set()

    result = ToolExecutor().execute(ToolExecutorRequest(
        call=_call(tool, {"value": "secret-not-public"}), runtime_snapshot=_snapshot(tool),
        workspace_root=tmp_path, operation_store_required=False,
        on_handler_progress=progress, handler_progress_interval_seconds=0.02,
    ))
    assert result.result.ok is not raises
    assert events and all(e["wait_state"] == "handler_result" for e in events)
    assert events[0]["elapsed_seconds"] >= 0.01
    assert "secret-not-public" not in str(events)
    before = len(events)
    time.sleep(0.05)
    assert len(events) == before


def test_no_liveness_for_rejected_or_already_cancelled_call(tmp_path):
    tool = _CountingTool()
    events = []
    request = ToolExecutorRequest(call=_call(tool, {"value": "test"}), runtime_snapshot=_snapshot(tool),
        workspace_root=tmp_path, operation_store_required=False, on_handler_progress=events.append,
        handler_progress_interval_seconds=0.01)
    invalid = replace(request.call, arguments={})
    assert not ToolExecutor().execute(replace(request, call=invalid)).result.ok
    token = CancellationToken()
    token.cancel()
    assert not ToolExecutor().execute(replace(request, cancellation_token=token)).result.ok
    assert not events and tool.executions == 0


def test_cancelled_handler_stops_heartbeat_even_before_handler_returns(tmp_path):
    token = CancellationToken()
    pulse = threading.Event()
    tool = SilentTool(pulse)
    events = []

    def progress(event):
        events.append(event)
        token.cancel()
        time.sleep(0.04)
        pulse.set()

    ToolExecutor().execute(ToolExecutorRequest(call=_call(tool, {"value": "test"}),
        runtime_snapshot=_snapshot(tool), workspace_root=tmp_path, operation_store_required=False,
        on_handler_progress=progress, handler_progress_interval_seconds=0.01, cancellation_token=token))
    assert len(events) == 1


def test_original_gateway_projection_shows_real_elapsed_without_model_or_stdout(tmp_path):
    writer = BufferedChunkStreamWriter(tmp_path / "chunks.jsonl", delivery_channel="feishu")
    event = {"call_id": "call-live", "tool": "run_command", "phase": "running",
             "status": "执行中", "wait_state": "handler_result", "elapsed_seconds": 61.25}
    writer.write_tool_liveness(event)
    assert public_progress(writer.chunk_path, 0)[0][0]["level"] == "minimal"
    assert _render_gateway_progress(public_progress(writer.chunk_path, 0)[0][0]) == "执行中：run_command（61.25 秒），等待工具结果"
    writer.set_verbose_level("stream", preview_max_chars=100)
    writer.write_tool_liveness(event)
    public, _ = public_progress(writer.chunk_path, 0, channel="feishu")
    assert public[1] == {"kind": "process_settings", "verbose_level": "stream"}
    assert public[2]["preview_max_chars"] == 100
    text = _render_gateway_progress(public[2])
    assert "61.25" in text and "仍在执行" in text and "等待工具结果" in text
    writer.rich_transcript = True
    writer.write_tool_liveness(event)
    assert len(public_progress(writer.chunk_path, 0)[0]) == 3


def test_real_model_tool_seam_passes_liveness_into_registry(gateway, tmp_path):
    from agent_py_agent.agent.agent_core.tool_call_runtime import (
        ToolCallRuntimeRequest,
        execute_traced_tool_call,
    )
    from agent_py_agent.agent.agent_core.tool_loop.round_execution import ToolCallExecuteParams

    pulse = threading.Event()
    tool = SilentTool(pulse)
    agent, _paths, _server, _events = gateway
    params = _params(agent, tool)
    writer = BufferedChunkStreamWriter(tmp_path / "chunks.jsonl", delivery_channel="feishu")
    writer.set_verbose_level("stream")
    original = writer.write_tool_liveness

    def observe(event, **kwargs):
        original(event, **kwargs)
        pulse.set()

    writer.write_tool_liveness = observe
    params = replace(params, effective_on_chunk=writer)
    agent.config.im_stream_heartbeat_seconds = 1
    call = replace(_call(tool, {"value": "no-output"}), run_id=params.run_id, attempt_id=params.attempt_id)
    execution = execute_traced_tool_call(ToolCallRuntimeRequest(agent, ToolCallExecuteParams(params, 1, 1, call), call))
    assert execution.result.ok
    public, _ = public_progress(writer.chunk_path, 0)
    assert public[0] == {"kind": "process_settings", "verbose_level": "stream"}
    assert public[1]["round"] == public[1]["call_index"] == 1
    assert public[1]["elapsed_seconds"] >= 0.9


def test_real_silent_shell_updates_window_and_stops_after_final(tmp_path):
    from agent_py_agent.agent.adapter.delivery import (
        GatewayReplyDeliveryStore,
        GatewayReplyDeliveryWorker,
        PendingGatewayReply,
    )
    from agent_py_agent.agent.adapter.progress_draft import GatewayProgressBatch, send_gateway_draft
    from agent_py_agent.agent.delivery import (
        ChannelAdapterRegistry,
        ChannelCapabilities,
        DeliveryService,
    )
    from agent_py_agent.agent.tooling.shell import ShellTool
    from agent_py_agent.tests.test_im_progress_draft import Adapter

    duration = float(os.environ.get("MY_AGENT_REAL_LONG_TOOL_SECONDS", "2.5"))
    interval = 120.0 if duration >= 125 else 1.0
    updates_expected = duration >= 245 or duration < 125
    writer = BufferedChunkStreamWriter(tmp_path / "chunks.jsonl", delivery_channel="feishu")
    writer.set_verbose_level("off", timezone="Asia/Shanghai")
    provider = Adapter()
    registry = ChannelAdapterRegistry()
    registry.register_adapter("feishu", provider, capabilities=ChannelCapabilities(edit_progress=True))
    service = DeliveryService(registry)
    # 目录名与产品一致，待发索引才是 WAL：命令结束时可能还有一拍在心跳线程里提交，主线程此刻读索引不能互相挡住。
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    final = [None]
    finals = []

    def poll(row):
        events, cursor = public_progress(writer.chunk_path, row.progress_cursor, channel="feishu")
        return GatewayProgressBatch(tuple(_render_gateway_progress(e) for e in events), cursor, "stream", True, 100,
                                    events[-1].get("updated_at", "") if events else "")

    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: final[0],
        deliver_response=lambda _, text: finals.append(text) or True, poll_progress=poll,
        deliver_progress=lambda row, text: send_gateway_draft(service, row, text))
    worker.enqueue(PendingGatewayReply(request_id="gw-real-silent", channel="feishu", user_id="ou_synthetic", message_id="om_synthetic"))

    # 命令要等该有的那次窗口更新真的送出才退出：固定只睡 2.5 秒时，慢机器上第一拍还没送完命令就结束了，第二拍不会再有。
    updated = tmp_path / "window-updated"

    def progress(event):
        writer.write_tool_liveness(event)
        worker.run_once()
        if provider.edits if updates_expected else provider.created:
            updated.touch()

    tool = ShellTool(tmp_path)
    started = time.monotonic()
    command = f"sleep {duration:g}; until [ -e {shlex.quote(str(updated))} ]; do sleep 0.05; done"
    result = ToolExecutor().execute(ToolExecutorRequest(call=_call(tool, {"command": command, "timeout": int(duration) + 16}),
        runtime_snapshot=_snapshot(tool), workspace_root=tmp_path, operation_store_required=False,
        on_handler_progress=progress, handler_progress_interval_seconds=interval))
    assert result.result.ok and result.result.handler_executed, (result.result.error_code, result.result.output)
    assert time.monotonic() - started >= duration
    assert len(provider.created) == 1
    preview = store.pending()[0].progress_draft["content"]
    assert "执行中：run_command" in preview and "更新于 " in preview and len(preview) <= 100
    if updates_expected:
        assert provider.edits and all(identity == "om_preview" for identity, _ in provider.edits)
    final[0] = "独立完整最终结果"
    worker.run_once()
    assert finals == [final[0]] and not store.pending()
    count = len(provider.edits)
    time.sleep(0.05)
    worker.run_once()
    assert len(provider.edits) == count


def test_guarded_tool_wait_drops_pending_append_after_handler_returns(tmp_path):
    from agent_py_agent.agent.common.json_io import locked_json_path

    entered, release_handler, callback_done, completed = (threading.Event() for _ in range(4))
    writer = BufferedChunkStreamWriter(tmp_path / 'chunks.jsonl', delivery_channel='feishu')
    results = []

    class BlockedTool(_CountingTool):
        def execute(self, params):
            assert release_handler.wait(2)
            return ToolHandlerOutcome(self.model_spec.name, True, 'done')

    def progress(event, *, still_current):
        entered.set()
        try:
            writer.write_tool_liveness(event, still_current=still_current)
        finally:
            callback_done.set()

    tool = BlockedTool()

    def execute():
        results.append(ToolExecutor().execute(ToolExecutorRequest(call=_call(tool, {'value': 'synthetic'}),
            runtime_snapshot=_snapshot(tool), workspace_root=tmp_path, operation_store_required=False,
            on_handler_progress_guarded=progress, handler_progress_interval_seconds=.02)))
        completed.set()

    worker = threading.Thread(target=execute)
    with locked_json_path(writer.chunk_path):
        worker.start()
        try:
            assert entered.wait(1)
            release_handler.set()
            assert completed.wait(.4), 'handler 返回后被展示锁阻塞'
            assert not writer.chunk_path.exists()
        finally:
            release_handler.set()
    worker.join(2)
    assert callback_done.wait(1)
    assert results[0].result.ok and not writer.chunk_path.exists()


def test_guarded_callback_is_single_selected_publisher(tmp_path):
    pulse, opaque, guarded = threading.Event(), [], []
    tool = SilentTool(pulse)

    def publish(event, *, still_current):
        assert still_current()
        guarded.append(event)
        pulse.set()

    result = ToolExecutor().execute(ToolExecutorRequest(call=_call(tool, {'value': 'synthetic'}),
        runtime_snapshot=_snapshot(tool), workspace_root=tmp_path, operation_store_required=False,
        on_handler_progress=opaque.append, on_handler_progress_guarded=publish,
        handler_progress_interval_seconds=.02))
    assert result.result.ok and len(guarded) == 1 and not opaque


def test_heartbeat_recovers_transient_sink_fault_and_bounds_persistent_fault():
    from agent_py_agent.agent.tooling.liveness import ActivityHeartbeat
    recovered = threading.Event()
    calls = []
    def sink(event):
        calls.append(event)
        if len(calls) == 1:
            raise OSError("transient")
        recovered.set()
    beat = ActivityHeartbeat({"call_id": "exact"}, sink=sink, interval_seconds=.01)
    beat.start()
    assert recovered.wait(1)
    beat.close()
    assert len(calls) >= 2 and calls[1]["elapsed_seconds"] > calls[0]["elapsed_seconds"]
    assert all(row["call_id"] == "exact" for row in calls)
    failures = []
    third_failure = threading.Event()
    fourth_failure = threading.Event()

    def broken(event):
        failures.append(event)
        if len(failures) == 3:
            third_failure.set()
        elif len(failures) == 4:
            fourth_failure.set()
        raise OSError("persistent")
    beat = ActivityHeartbeat({"call_id": "exact"}, sink=broken, interval_seconds=.01)
    beat.start()
    assert third_failure.wait(1)
    assert not fourth_failure.wait(.08)
    assert len(failures) == 3
    assert beat.close()
