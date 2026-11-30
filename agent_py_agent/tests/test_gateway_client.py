from __future__ import annotations

"""gateway client regression tests."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import (
    GatewayPaths,
    gateway_paths,
    gateway_response_path,
    read_json_file,
    write_gateway_request,
)
from agent_py_agent.agent.gateway_parts.request_worker import (
    GatewayAskParams,
    _process_gateway_requests,
    submit_gateway_ask,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli import gateway_client
from agent_py_agent.cli.chat_parts.gateway_client import poll_gateway_chunks


@pytest.mark.parametrize("raw", [
    "/plugins", "/plugins@", "/plugins@Demo", '/plugins@demo run --path "a b" -- -x',
])
@pytest.mark.parametrize("system_task", [None, {"kind": "audit_prepare"}])
def test_plugin_input_is_rejected_before_request_allocation(tmp_path, monkeypatch, raw, system_task):
    from agent_py_agent.agent.gateway_parts import request_client
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path)
    allocated = MagicMock(side_effect=AssertionError("错误命令不能分配或写入请求"))
    monkeypatch.setattr(request_client, "new_gateway_request_id", allocated)
    with pytest.raises(ValueError, match="系统命令"):
        submit_gateway_ask(
            paths, params=GatewayAskParams(prompt=raw, system_task=system_task),
            on_request_allocated=allocated,
        )
    allocated.assert_not_called()
    assert list(paths.inbox.glob("*.json")) == []


# LLM: Client polling tests must create the same canonical terminal envelope as the worker; a
# standalone response dict is intentionally not accepted as completion evidence.
# 函数用途: 为 Gateway 客户端轮询测试构造唯一终态归档。
def _terminal_envelope(request_id: str, response: dict) -> dict:
    terminal_response = {"id": request_id, **response}
    return {
        "schema_version": "gateway_terminal_request.v1",
        "id": request_id,
        "status": str(terminal_response.get("status") or "done"),
        "turn_phase": "closed",
        "terminal_response": terminal_response,
    }


def test_default_gateway_entry_can_reach_chat_handler():
    """默认 gateway 入口必须能找到 chat 处理函数。"""

    assert callable(gateway_client.cmd_chat)


def test_bare_gateway_entry_never_scans_or_prompts_for_global_tasks(monkeypatch) -> None:
    args = SimpleNamespace(plain=False)
    entered: list[object] = []

    monkeypatch.setattr(gateway_client, "ensure_gateway_started", lambda _args: 0)
    monkeypatch.setattr(
        gateway_client,
        "make_agent",
        lambda _args: (_ for _ in ()).throw(AssertionError("不得构造本地 Agent 扫全局任务")),
    )
    monkeypatch.setattr(gateway_client, "cmd_chat", lambda current: entered.append(current) or 0)

    assert gateway_client.cmd_default(args) == 0
    assert entered == [args]
    assert args.gateway is True
    assert args.app_scrollback is True


def test_submit_gateway_ask_uses_collision_safe_ids(tmp_path, monkeypatch):
    """Concurrent chat submits must not overwrite requests created in the same millisecond."""

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            gateway_workspace="gateway",
            local_store_path="local_store/local.db",
            local_store_files_dir="local_store/files",
            local_store_events_path="local_store/events.jsonl",
        ),
        tmp_path,
    )
    paths = gateway_paths(agent)
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.request_worker.time.time", lambda: 1234567890.123)

    ids = [
        submit_gateway_ask(paths, params=GatewayAskParams(prompt=f"message {index}", save=False))[0]
        for index in range(20)
    ]

    assert len(set(ids)) == len(ids)
    assert len(list(paths.inbox.glob("*.json"))) == len(ids)


def test_submit_gateway_ask_records_explicit_rich_transcript_capability(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")),
        tmp_path,
    )
    paths = gateway_paths(agent)

    _request_id, request_path, _response_path = submit_gateway_ask(
        paths,
        params=GatewayAskParams(
            prompt="hello",
            save=False,
            interactive_approvals=True,
            rich_transcript=True,
        ),
    )

    payload = read_json_file(request_path)
    assert payload["client_capabilities"] == {
        "tool_approval": True,
        "rich_transcript": True,
    }


def test_submit_gateway_ask_carries_typed_client_workspace(tmp_path) -> None:
    service_root = tmp_path / "service"
    project_root = tmp_path / "project"
    project_root.mkdir()
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")),
        service_root,
    )

    _request_id, request_path, _response_path = submit_gateway_ask(
        gateway_paths(agent),
        params=GatewayAskParams(
            prompt="在当前目录工作",
            save=False,
            workspace_root=str(project_root),
            workspace_roots=[str(project_root)],
        ),
    )

    payload = read_json_file(request_path)
    assert payload["workspace"] == {
        "cwd": str(project_root.resolve()),
        "roots": [str(project_root.resolve())],
    }


def test_gateway_json_polling_suppresses_stream_chunks(tmp_path, capsys):
    """`gateway ask --json` must keep stdout parseable JSON, without streamed text before it."""

    request_id = "gw-json"
    paths = GatewayPaths(
        root=tmp_path,
        pid=tmp_path / "gateway.pid",
        adapter_pid=tmp_path / "adapter.pid",
        state=tmp_path / "state.json",
        heartbeat=tmp_path / "heartbeat.json",
        stop_request=tmp_path / "stop.request",
        log=tmp_path / "gateway.log",
        inbox=tmp_path / "pending",
        processing=tmp_path / "processing",
        done=tmp_path / "done",
        failed=tmp_path / "failed",
        responses=tmp_path / "responses",
        history=tmp_path / "history.jsonl",
    )
    paths.processing.mkdir(parents=True)
    paths.responses.mkdir(parents=True)
    paths.terminal.mkdir(parents=True)
    (paths.processing / f"{request_id}.chunks.jsonl").write_text(
        json.dumps({"text": "STREAMED"}) + "\n",
        encoding="utf-8",
    )
    response_path = paths.responses / f"{request_id}.json"
    (paths.terminal / f"{request_id}.json").write_text(
        json.dumps(_terminal_envelope(request_id, {"ok": True, "response": "DONE"})),
        encoding="utf-8",
    )

    result = gateway_client._poll_gateway_response(
        gateway_client.GatewayAskContext(
            agent=object(),
            paths=paths,
            request_id=request_id,
            request_path=paths.processing / f"{request_id}.json",
            response_path=response_path,
            timeout=1,
            stream_output=False,
        )
    )
    payload = result.payload

    assert payload["response"] == "DONE"
    assert result.streamed_text is False
    assert capsys.readouterr().out == ""


def test_gateway_poll_reports_bad_canonical_terminal_json(tmp_path):
    request_id = "gw-bad-response"
    paths = GatewayPaths(
        root=tmp_path,
        pid=tmp_path / "gateway.pid",
        adapter_pid=tmp_path / "adapter.pid",
        state=tmp_path / "state.json",
        heartbeat=tmp_path / "heartbeat.json",
        stop_request=tmp_path / "stop.request",
        log=tmp_path / "gateway.log",
        inbox=tmp_path / "pending",
        processing=tmp_path / "processing",
        done=tmp_path / "done",
        failed=tmp_path / "failed",
        responses=tmp_path / "responses",
        history=tmp_path / "history.jsonl",
    )
    paths.processing.mkdir(parents=True)
    paths.responses.mkdir(parents=True)
    paths.terminal.mkdir(parents=True)
    response_path = paths.responses / f"{request_id}.json"
    (paths.terminal / f"{request_id}.json").write_text("{bad json", encoding="utf-8")

    result = gateway_client._poll_gateway_response(
        gateway_client.GatewayAskContext(
            agent=object(),
            paths=paths,
            request_id=request_id,
            request_path=paths.processing / f"{request_id}.json",
            response_path=response_path,
            timeout=0.2,
            stream_output=False,
        )
    )
    payload = result.payload

    assert payload["error_code"] == "GATEWAY_RESPONSE_LOAD_ERROR"
    assert payload["response_load_error"]["context"] == "gateway.cli.terminal.read"


def test_gateway_result_reports_bad_canonical_terminal_json(tmp_path, monkeypatch, capsys):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            gateway_workspace="gateway",
            local_store_path="local_store/local.db",
            local_store_files_dir="local_store/files",
            local_store_events_path="local_store/events.jsonl",
        ),
        tmp_path,
    )
    request_id = "gw-result-bad-response"
    paths = gateway_paths(agent)
    paths.terminal.mkdir(parents=True, exist_ok=True)
    (paths.terminal / f"{request_id}.json").write_text("{bad json", encoding="utf-8")
    monkeypatch.setattr(gateway_client, "make_agent", lambda _args: agent)

    code = gateway_client.cmd_gateway_result(
        SimpleNamespace(request_id=request_id, json=True, show_prompt=False)
    )

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_code"] == "GATEWAY_RESPONSE_LOAD_ERROR"
    assert payload["response_load_error"]["context"] == "gateway.cli.result.terminal.read"


def test_gateway_stream_chunk_skips_bad_line_and_continues(tmp_path, capsys):
    class Spinner:
        def __init__(self) -> None:
            self.stopped = False

        def stop(self) -> None:
            self.stopped = True

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text(
        "{bad json\n" + json.dumps({"text": "VISIBLE"}) + "\n",
        encoding="utf-8",
    )

    consumed = gateway_client._stream_chunk_lines(chunk_path, Spinner())

    captured = capsys.readouterr()
    assert consumed == 2
    assert captured.out == "VISIBLE"
    assert "gateway stream chunk load_error" in captured.err


def test_gateway_stream_reads_archived_chunk_file(tmp_path, capsys):
    class Spinner:
        def stop(self) -> None:
            pass

    processing = tmp_path / "requests" / "processing"
    done = tmp_path / "requests" / "done"
    done.mkdir(parents=True)
    chunk_path = processing / "req.chunks.jsonl"
    archived_chunk_path = done / "req.chunks.jsonl"
    archived_chunk_path.write_text(json.dumps({"text": "ARCHIVED"}) + "\n", encoding="utf-8")

    state = gateway_client.GatewayStreamState()
    consumed = gateway_client._stream_chunk_lines(chunk_path, Spinner(), state)

    captured = capsys.readouterr()
    assert consumed == 1
    assert captured.out == "ARCHIVED"


def test_gateway_stream_waits_for_incomplete_jsonl_tail(tmp_path, capsys):
    class Spinner:
        def stop(self) -> None:
            pass

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text('{"text":"半截', encoding="utf-8")
    state = gateway_client.GatewayStreamState()

    assert gateway_client._stream_chunk_lines(chunk_path, Spinner(), state) == 0
    assert state.chunk_offset == 0
    assert capsys.readouterr().err == ""
    with chunk_path.open("a", encoding="utf-8") as handle:
        handle.write('内容"}\n')

    assert gateway_client._stream_chunk_lines(chunk_path, Spinner(), state) == 1
    captured = capsys.readouterr()
    assert captured.out == "半截内容"
    assert captured.err == ""


def test_typed_commentary_is_visible_but_does_not_hide_final_response(tmp_path, capsys):
    class Spinner:
        def stop(self) -> None:
            pass

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text(
        json.dumps({"kind": "assistant_commentary", "text": "我先检查。"}) + "\n",
        encoding="utf-8",
    )
    state = gateway_client.GatewayStreamState()

    gateway_client._stream_chunk_lines(chunk_path, Spinner(), state)

    assert capsys.readouterr().out == "我先检查。"
    assert state.chunks_printed == 1
    assert state.visible_chunks == 0


def test_typed_progress_obeys_verbose_level_and_never_hides_final(tmp_path, capsys):
    class Spinner:
        def stop(self) -> None:
            pass

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "kind": "tool_progress",
                        "verbose_level": "off",
                        "text": "HIDDEN",
                    }
                ),
                json.dumps(
                    {
                        "kind": "tool_progress",
                        "verbose_level": "on",
                        "text": "VISIBLE",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    state = gateway_client.GatewayStreamState()

    gateway_client._stream_chunk_lines(chunk_path, Spinner(), state)

    assert capsys.readouterr().out == "VISIBLE"
    assert state.chunks_printed == 2
    assert state.visible_chunks == 0


def test_chat_gateway_poll_drains_chunks_when_response_is_ready(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    terminal_path = tmp_path / "terminal.json"
    chunk_path.write_text(
        json.dumps({"text": "hello"}) + "\n" + json.dumps({"text": " world"}) + "\n",
        encoding="utf-8",
    )
    terminal_path.write_text(
        json.dumps(
            _terminal_envelope("terminal", {"ok": True, "response": "hello world"})
        ),
        encoding="utf-8",
    )
    seen: list[str] = []
    visible_chunks_ref = [0]

    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            9999999999,
            lambda chunk: seen.append(chunk) or True,
            [0],
            visible_chunks_ref,
        )
    )

    assert response["response"] == "hello world"
    assert seen == ["hello", " world"]
    assert visible_chunks_ref == [2]


def test_chat_gateway_poll_uses_processing_activity_as_inactivity_lease(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    processing_path = tmp_path / "req.json"
    terminal_path = tmp_path / "terminal.json"
    processing_path.write_text("{}", encoding="utf-8")

    def active_request() -> None:
        time.sleep(0.04)
        processing_path.write_text('{"heartbeat": 1}', encoding="utf-8")
        time.sleep(0.04)
        processing_path.write_text('{"heartbeat": 2}', encoding="utf-8")
        time.sleep(0.04)
        terminal_path.write_text(
            json.dumps(
                _terminal_envelope(
                    "terminal",
                    {"ok": True, "response": "finished after initial deadline"},
                )
            ),
            encoding="utf-8",
        )

    worker = threading.Thread(target=active_request)
    worker.start()
    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            time.time() + 0.05,
            lambda _chunk: False,
            [0],
            activity_paths=(processing_path,),
            inactivity_timeout_seconds=0.15,
        )
    )
    worker.join(timeout=1)

    assert response["response"] == "finished after initial deadline"


def test_chat_poll_reads_existing_terminal_even_after_wait_deadline(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    terminal = tmp_path / "finished.json"
    terminal.write_text(json.dumps(_terminal_envelope(
        "finished", {"ok": True, "response": "主机恢复时已经完成"},
    )), encoding="utf-8")
    response = poll_gateway_chunks(GatewayChunkPollRequest(
        tmp_path / "old-processing.chunks.jsonl", terminal, time.time() - 10,
        lambda _: False, [0],
    ))
    assert response["response"] == "主机恢复时已经完成"


def test_tui_wait_timeout_keeps_original_cursor_until_late_terminal(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_parts import gateway_client as client

    ticks, waits, delays, seen = [0.0], [], [], []
    terminal, chunks = tmp_path / "req.json", tmp_path / "req.chunks.jsonl"
    chunks.write_text(json.dumps({"text": "先到"}) + "\n", encoding="utf-8")

    def advance(seconds):
        ticks[0] += seconds
        delays.append(seconds)
        if ticks[0] >= 1.5 and not terminal.exists():
            with chunks.open("a", encoding="utf-8") as target:
                target.write(json.dumps({"text": "后到"}) + "\n")
            terminal.write_text(json.dumps(_terminal_envelope(
                "req", {"ok": True, "response": "原请求的完成结果"},
            )), encoding="utf-8")

    monkeypatch.setattr(client, "time", SimpleNamespace(
        time=lambda: 100 + ticks[0], monotonic=lambda: ticks[0], sleep=advance,
    ))
    cursor, count = [0], [0]
    response = client.poll_gateway_chunks(client.GatewayChunkPollRequest(
        chunks, terminal, 100.15, lambda text: seen.append(text) or True, count,
        chunk_offset_ref=cursor, inactivity_timeout_seconds=0.15,
        on_wait_timeout=lambda: waits.append(ticks[0]), is_wait_cancelled=lambda: False,
    ))
    assert waits and response["response"] == "原请求的完成结果"
    assert seen == ["先到", "后到"] and count == [2]
    assert cursor == [chunks.stat().st_size]
    assert max(delays) <= 1.0 and len(delays) < 12


def test_tui_exit_stops_only_local_observation(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    processing = tmp_path / "processing.json"
    processing.write_text('{"status":"processing"}', encoding="utf-8")
    with pytest.raises(InterruptedError, match="观察已退出"):
        poll_gateway_chunks(GatewayChunkPollRequest(
            tmp_path / "req.chunks.jsonl", tmp_path / "terminal.json", time.time() + 100,
            lambda _: False, [0], is_wait_cancelled=lambda: True,
        ))
    assert processing.read_text() == '{"status":"processing"}'
    assert not (tmp_path / "terminal.json").exists()


@pytest.mark.parametrize("clock_jump", [3600.0, -3600.0])
def test_chat_poll_ignores_wall_clock_adjustment(tmp_path, monkeypatch, clock_jump):
    from agent_py_agent.cli.chat_parts import gateway_client as client

    terminal = tmp_path / "req.json"
    ticks = [0.0]

    def advance(seconds):
        ticks[0] += seconds
        if ticks[0] >= 0.3:
            terminal.write_text(json.dumps(_terminal_envelope(
                "req", {"ok": True, "response": "真实回执"},
            )), encoding="utf-8")

    monkeypatch.setattr(client, "time", SimpleNamespace(
        time=lambda: 100.0 + ticks[0] + (clock_jump if ticks[0] else 0.0),
        monotonic=lambda: ticks[0], sleep=advance,
    ))
    response = client.poll_gateway_chunks(client.GatewayChunkPollRequest(
        tmp_path / "req.chunks.jsonl", terminal, 100.5, lambda _: False, [0],
    ))
    assert response["response"] == "真实回执"


def test_chat_poll_backward_clock_does_not_extend_inactive_wait(tmp_path, monkeypatch):
    from agent_py_agent.cli.chat_parts import gateway_client as client

    terminal = tmp_path / "req.json"
    ticks = [0.0]

    def advance(seconds):
        ticks[0] += seconds
        if ticks[0] >= 0.8:
            terminal.write_text(json.dumps(_terminal_envelope(
                "req", {"ok": True, "response": "过期后的回执"},
            )), encoding="utf-8")

    monkeypatch.setattr(client, "time", SimpleNamespace(
        time=lambda: 100.0 + ticks[0] - (3600 if ticks[0] else 0),
        monotonic=lambda: ticks[0], sleep=advance,
    ))
    response = client.poll_gateway_chunks(client.GatewayChunkPollRequest(
        tmp_path / "req.chunks.jsonl", terminal, 100.3, lambda _: False, [0],
    ))
    assert response == {}
    assert ticks[0] < 0.8


def test_chat_commentary_does_not_claim_terminal_response_stream(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    terminal_path = tmp_path / "req.json"
    chunk_path.write_text(
        json.dumps({"kind": "assistant_commentary", "text": "我先检查。"}) + "\n",
        encoding="utf-8",
    )
    terminal_path.write_text(
        json.dumps(_terminal_envelope("req", {"ok": True, "response": "检查完成。"})),
        encoding="utf-8",
    )
    seen: list[str] = []
    visible_chunks_ref = [0]

    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            9999999999,
            lambda chunk: seen.append(chunk) or True,
            [0],
            visible_chunks_ref,
        )
    )

    assert response["response"] == "检查完成。"
    assert seen == ["我先检查。"]
    assert visible_chunks_ref == [0]


def test_chat_gateway_typed_consumer_bypasses_legacy_projection(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    terminal_path = tmp_path / "req.json"
    rows = [
        {"kind": "assistant_commentary", "text": "typed commentary"},
        {"kind": "assistant_final", "text": "typed final"},
    ]
    chunk_path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    terminal_path.write_text(
        json.dumps(_terminal_envelope("req", {"ok": True, "response": "typed final"})),
        encoding="utf-8",
    )
    typed: list[dict] = []
    legacy: list[str] = []
    visible_chunks_ref = [0]

    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            9999999999,
            lambda chunk: legacy.append(chunk) or True,
            [0],
            visible_chunks_ref,
            on_event=lambda event: typed.append(event) or True,
        )
    )

    assert response["response"] == "typed final"
    assert typed == rows
    assert legacy == []
    assert visible_chunks_ref == [1]


def test_chat_gateway_typed_consumer_failure_falls_back_to_text(tmp_path, capsys):
    from agent_py_agent.cli.chat_parts import gateway_client as chat_gateway_client
    from agent_py_agent.cli.chat_parts.gateway_client import ChunkFilePollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text(json.dumps({"text": "fallback"}) + "\n", encoding="utf-8")
    seen: list[str] = []

    def broken_consumer(_event):
        raise RuntimeError("render failed")

    chunks, visible, _offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(
            chunk_path,
            lambda chunk: seen.append(chunk) or True,
            0,
            0,
            0,
            broken_consumer,
        )
    )

    assert (chunks, visible) == (1, 1)
    assert seen == ["fallback"]
    assert "consumer_exception" in capsys.readouterr().err


def test_chat_gateway_chunk_poll_reads_only_new_tail(tmp_path):
    from agent_py_agent.cli.chat_parts import gateway_client as chat_gateway_client
    from agent_py_agent.cli.chat_parts.gateway_client import ChunkFilePollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text(json.dumps({"text": "first"}) + "\n", encoding="utf-8")
    seen: list[str] = []

    chunks, visible, offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(chunk_path, lambda chunk: seen.append(chunk) or True, 0, 0, 0)
    )
    with open(chunk_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"text": "second"}) + "\n")
    chunks, visible, offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(chunk_path, lambda chunk: seen.append(chunk) or True, chunks, visible, offset)
    )

    assert seen == ["first", "second"]
    assert chunks == 2
    assert visible == 2


def test_chat_gateway_chunk_poll_keeps_partial_tail_for_next_read(tmp_path, capsys):
    from agent_py_agent.cli.chat_parts import gateway_client as chat_gateway_client
    from agent_py_agent.cli.chat_parts.gateway_client import ChunkFilePollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text('{"text":"未写完', encoding="utf-8")
    seen: list[str] = []

    chunks, visible, offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(chunk_path, lambda chunk: seen.append(chunk) or True, 0, 0, 0)
    )
    assert (chunks, visible, offset) == (0, 0, 0)
    assert capsys.readouterr().err == ""
    with chunk_path.open("a", encoding="utf-8") as handle:
        handle.write('的行"}\n')

    chunks, visible, offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(chunk_path, lambda chunk: seen.append(chunk) or True, chunks, visible, offset)
    )

    assert seen == ["未写完的行"]
    assert (chunks, visible) == (1, 1)
    assert offset == chunk_path.stat().st_size
    assert capsys.readouterr().err == ""


def test_chat_gateway_chunk_poll_reads_archived_tail(tmp_path):
    from agent_py_agent.cli.chat_parts import gateway_client as chat_gateway_client
    from agent_py_agent.cli.chat_parts.gateway_client import ChunkFilePollRequest

    processing = tmp_path / "requests" / "processing"
    done = tmp_path / "requests" / "done"
    done.mkdir(parents=True)
    chunk_path = processing / "req.chunks.jsonl"
    archived_chunk_path = done / "req.chunks.jsonl"
    archived_chunk_path.write_text(json.dumps({"text": "archived"}) + "\n", encoding="utf-8")
    seen: list[str] = []

    chunks, visible, offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(chunk_path, lambda chunk: seen.append(chunk) or True, 0, 0, 0)
    )

    assert seen == ["archived"]
    assert chunks == 1
    assert visible == 1
    assert offset > 0


def test_chat_gateway_poll_skips_bad_chunk_line_and_continues(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    terminal_path = tmp_path / "req.json"
    chunk_path.write_text(
        "{bad json\n" + json.dumps({"text": "ok"}) + "\n",
        encoding="utf-8",
    )
    terminal_path.write_text(
        json.dumps(_terminal_envelope("req", {"ok": True, "response": "done"})),
        encoding="utf-8",
    )
    seen: list[str] = []
    visible_chunks_ref = [0]
    chunks_printed_ref = [0]

    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            9999999999,
            lambda chunk: seen.append(chunk) or True,
            chunks_printed_ref,
            visible_chunks_ref,
        )
    )

    assert response["response"] == "done"
    assert seen == ["ok"]
    assert chunks_printed_ref == [2]
    assert visible_chunks_ref == [1]


def test_chat_gateway_poll_reports_bad_canonical_terminal_json(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    terminal_path = tmp_path / "req.json"
    chunk_path.write_text("", encoding="utf-8")
    terminal_path.write_text("{bad json", encoding="utf-8")

    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            time.time() + 0.2,
            lambda _chunk: False,
            [0],
        )
    )

    assert response["error_code"] == "GATEWAY_RESPONSE_LOAD_ERROR"
    assert response["response_load_error"]["context"] == "gateway.chat.terminal.read"


def test_gateway_response_poll_state_reads_only_when_file_changes(tmp_path):
    response_path = tmp_path / "response.json"
    state = _gateway_response_poll_state()

    assert _response_poll_once(response_path, state) == {}, "文件还不存在时不读"

    _write_response_file(response_path, {"ok": True, "response": "first"})
    assert _response_poll_once(response_path, state)["response"] == "first"
    assert _response_poll_once(response_path, state) == {}, "指纹没变时只 stat 不读"

    _write_response_file(response_path, {"ok": True, "response": "second", "extra": "changed"})
    assert _response_poll_once(response_path, state)["response"] == "second"


# 函数用途: 把响应文件 mtime 拨到粗窗口之外，让“指纹没变就跳过”的断言不受 2 秒保护窗影响。
def _set_response_file_old(path) -> None:
    import os

    old_ns = time.time_ns() - 3_000_000_000
    os.utime(path, ns=(old_ns, old_ns))


# 函数用途: 写一份响应文件并置为窗口外，模拟一次已经稳定下来的响应投影。
def _write_response_file(path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    _set_response_file_old(path)


# 函数用途: 建一个响应轮询去重状态，供本文件的两条轮询用例复用。
def _gateway_response_poll_state():
    from agent_py_agent.agent.gateway_parts.response_renderer import GatewayResponsePollState

    return GatewayResponsePollState()


# 函数用途: 调一次“变了才读”的响应文件入口，统一 context 便于断言。
def _response_poll_once(response_path, state) -> dict:
    from agent_py_agent.agent.gateway_parts.response_renderer import (
        read_gateway_response_file_when_ready,
    )

    return read_gateway_response_file_when_ready(
        response_path,
        state=state,
        context="gateway.test.response.read",
    )


def test_gateway_response_poll_state_reloads_same_mtime_atomic_replace(tmp_path):
    """同一 mtime、同一大小、只换 inode：既有响应文件入口也必须重读（只修一处的变异会被本条抓住）。"""
    import os

    from agent_py_agent.agent.gateway_parts.response_renderer import (
        GatewayResponsePollState,
        read_gateway_response_file_when_ready,
    )

    response_path = tmp_path / "response.json"
    # 两代载荷必须等长：本用例要求“同 mtime、同大小、只换 inode”。
    response_path.write_text(json.dumps({"ok": True, "response": "first!"}), encoding="utf-8")
    old_ns = time.time_ns() - 3_000_000_000
    os.utime(response_path, ns=(old_ns, old_ns))
    before = response_path.stat()

    state = GatewayResponsePollState()
    assert read_gateway_response_file_when_ready(
        response_path, state=state, context="gateway.test.response.read"
    )["response"] == "first!"
    assert read_gateway_response_file_when_ready(
        response_path, state=state, context="gateway.test.response.read"
    ) == {}

    replacement = tmp_path / "response.json.tmp"
    replacement.write_text(json.dumps({"ok": True, "response": "second"}), encoding="utf-8")
    os.replace(replacement, response_path)
    os.utime(response_path, ns=(old_ns, old_ns))
    after = response_path.stat()
    assert after.st_mtime_ns == before.st_mtime_ns and after.st_size == before.st_size
    assert after.st_ino != before.st_ino

    assert read_gateway_response_file_when_ready(
        response_path, state=state, context="gateway.test.response.read"
    )["response"] == "second", "只换 inode 的原子替换必须让轮询去重失效"


def test_chat_gateway_poll_consumes_but_does_not_show_invisible_chunks(tmp_path):
    from agent_py_agent.cli.chat_parts.gateway_client import GatewayChunkPollRequest

    chunk_path = tmp_path / "req.chunks.jsonl"
    terminal_path = tmp_path / "req.json"
    chunk_path.write_text(
        json.dumps({"text": "   \n"}) + "\n",
        encoding="utf-8",
    )
    terminal_path.write_text(
        json.dumps(
            _terminal_envelope("req", {"ok": True, "response": "archived response"})
        ),
        encoding="utf-8",
    )

    chunks_printed_ref = [0]
    visible_chunks_ref = [0]
    response = poll_gateway_chunks(
        GatewayChunkPollRequest(
            chunk_path,
            terminal_path,
            9999999999,
            lambda _chunk: False,
            chunks_printed_ref,
            visible_chunks_ref,
        )
    )

    assert response["response"] == "archived response"
    assert chunks_printed_ref == [1]
    assert visible_chunks_ref == [0]


def test_plain_gateway_commentary_does_not_hide_terminal_response(
    tmp_path,
    monkeypatch,
):
    from types import SimpleNamespace

    from agent_py_agent.cli.chat_parts import plain_handlers

    rendered: list[tuple[str, bool]] = []
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _paths: True)
    monkeypatch.setattr(
        plain_handlers,
        "_make_chunk_handler",
        lambda *_args, **_kwargs: (lambda _chunk: True, [True]),
    )
    monkeypatch.setattr(
        plain_handlers,
        "submit_chat_request",
        lambda *_args, **_kwargs: (
            "req-1",
            tmp_path / "req-1.chunks.jsonl",
            tmp_path / "req-1.json",
        ),
    )

    def poll(request):
        assert request.visible_chunks_ref is not None
        request.visible_chunks_ref[0] = 0  # commentary was visible; terminal was not
        return {"ok": True, "response": "真正的最终回答"}

    monkeypatch.setattr(plain_handlers, "poll_gateway_chunks", poll)
    monkeypatch.setattr(
        plain_handlers,
        "_render_if_needed",
        lambda _ctx, text, streamed: rendered.append((text, streamed)),
    )
    monkeypatch.setattr(plain_handlers, "_print_gateway_timing", lambda *_args: None)
    ctx = plain_handlers.PlainJobContext(
        job=SimpleNamespace(
            user="测试",
            prompt_files=[],
            show_prompt=False,
            inject=[],
            system_task=None,
        ),
        agent=SimpleNamespace(config=SimpleNamespace(agent_name="agent")),
        args=SimpleNamespace(no_save=False, gateway_timeout=1),
        paths=SimpleNamespace(terminal=tmp_path / "terminal"),
        assistant_outputs=[],
        build_history_context=lambda: "",
    )

    text, streamed = plain_handlers._plain_gateway_handle(ctx)

    assert text == "真正的最终回答"
    assert streamed is False
    assert rendered == [("真正的最终回答", False)]


def test_plain_gateway_user_stop_is_silent(
    tmp_path,
    monkeypatch,
):
    from types import SimpleNamespace

    from agent_py_agent.cli.chat_parts import plain_handlers

    rendered: list[tuple[str, bool]] = []
    monkeypatch.setattr(plain_handlers, "check_gateway_alive", lambda _paths: True)
    monkeypatch.setattr(
        plain_handlers,
        "_make_chunk_handler",
        lambda *_args, **_kwargs: (lambda _chunk: False, [False]),
    )
    monkeypatch.setattr(
        plain_handlers,
        "submit_chat_request",
        lambda *_args, **_kwargs: (
            "req-stop",
            tmp_path / "req-stop.chunks.jsonl",
            tmp_path / "req-stop.json",
        ),
    )
    monkeypatch.setattr(
        plain_handlers,
        "poll_gateway_chunks",
        lambda _request: {
            "ok": True,
            "status": "interrupted",
            "error_code": "INTERRUPTED",
            "response": "当前任务已停止。",
        },
    )
    monkeypatch.setattr(
        plain_handlers,
        "_render_if_needed",
        lambda _ctx, text, streamed: rendered.append((text, streamed)),
    )
    timing_calls: list[tuple] = []
    monkeypatch.setattr(
        plain_handlers,
        "_print_gateway_timing",
        lambda *_args: timing_calls.append(_args),
    )
    ctx = plain_handlers.PlainJobContext(
        job=SimpleNamespace(
            user="/stop",
            prompt_files=[],
            show_prompt=False,
            inject=[],
            system_task=None,
        ),
        agent=SimpleNamespace(config=SimpleNamespace(agent_name="agent")),
        args=SimpleNamespace(no_save=False, gateway_timeout=1),
        paths=SimpleNamespace(terminal=tmp_path / "terminal"),
        assistant_outputs=[],
        build_history_context=lambda: "",
    )

    text, streamed = plain_handlers._plain_gateway_handle(ctx)

    assert text == ""
    assert streamed is False
    assert rendered == []
    assert timing_calls == []


def test_plain_local_user_stop_is_silent(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.local_run_control import LocalRunControl
    from agent_py_agent.cli.chat_parts import plain_handlers

    rendered: list[tuple[str, bool]] = []
    result = SimpleNamespace(
        response="当前任务已停止。",
        runtime_status="cancelled",
        runtime_reason="user_stop",
        tool_rounds=0,
        prompt_token_estimate=0,
        memory_resume_context_injected=False,
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(agent_name="agent"),
        run=lambda *_args, **_kwargs: result,
    )
    monkeypatch.setattr(plain_handlers, "register_interruptible", lambda *_args: nullcontext())
    monkeypatch.setattr(
        plain_handlers,
        "_make_chunk_handler",
        lambda *_args, **_kwargs: (lambda _chunk: False, [False]),
    )
    monkeypatch.setattr(
        plain_handlers,
        "_render_if_needed",
        lambda _ctx, text, streamed: rendered.append((text, streamed)),
    )
    timing_calls: list[tuple] = []
    monkeypatch.setattr(
        plain_handlers,
        "_print_local_timing",
        lambda *_args: timing_calls.append(_args),
    )
    ctx = plain_handlers.PlainJobContext(
        job=SimpleNamespace(
            user="长任务",
            prompt_files=[],
            show_prompt=False,
            inject=[],
            system_task=None,
            request_id="req-local-stop",
        ),
        agent=agent,
        args=SimpleNamespace(no_save=False),
        paths=SimpleNamespace(),
        assistant_outputs=[],
        build_history_context=lambda: "",
        local_run=LocalRunControl("req-local-stop"),
    )

    text, streamed = plain_handlers._plain_local_handle(ctx)

    assert text == ""
    assert streamed is False
    assert rendered == []
    assert timing_calls == []


def test_gateway_claim_fence_write_failure_rolls_back_to_inbox(tmp_path, monkeypatch):
    """A claim-fence write failure must leave a retryable inbox request, not a half claim."""

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            gateway_workspace="gateway",
            local_store_path="local_store/local.db",
            local_store_files_dir="local_store/files",
            local_store_events_path="local_store/events.jsonl",
        ),
        tmp_path,
    )
    paths = gateway_paths(agent)
    request_id = "gwreq-lease-write-error"
    write_gateway_request(
        paths,
        {
            "id": request_id,
            "kind": "ask",
            "prompt": "lease write error should be reported",
            "inject": [],
            "prompt_files": [],
            "save": False,
            "include_prompt": False,
            "created_at": 1.0,
            "status": "pending",
            "attempts": 0,
        },
    )

    def fail_processing_lease_write(path, payload):
        if path.name == f"{request_id}.json":
            raise OSError("simulated long-path lease write failure")
        return None

    from agent_py_agent.agent.gateway_parts import queue_service

    original_write = queue_service.write_json_file_atomic

    def write_or_fail(path, payload, **kwargs):
        if path.parent == paths.processing and path.name == f"{request_id}.json":
            return fail_processing_lease_write(path, payload)
        return original_write(path, payload, **kwargs)

    monkeypatch.setattr(queue_service, "write_json_file_atomic", write_or_fail)

    processed = _process_gateway_requests(agent, paths)

    assert processed == 0
    assert (paths.inbox / f"{request_id}.json").exists()
    assert not (paths.processing / f"{request_id}.json").exists()
    assert not (paths.terminal / f"{request_id}.json").exists()
    assert not gateway_response_path(paths, request_id).exists()


def test_plain_projection_fails_closed_for_model_delta_rows() -> None:
    from agent_py_agent.agent.gateway_parts.response_renderer import (
        project_gateway_stream_chunk,
    )

    text, terminal = project_gateway_stream_chunk(
        {"kind": "model_delta", "text": "candidate 正文"}
    )
    assert text == ""
    assert terminal is False


def test_turn_resumed_row_is_silently_skipped_by_clients_that_do_not_know_it(tmp_path, capsys) -> None:
    from agent_py_agent.agent.gateway_parts.response_renderer import (
        project_gateway_stream_chunk,
    )
    from agent_py_agent.cli.chat_parts import gateway_client as chat_gateway_client
    from agent_py_agent.cli.chat_parts.gateway_client import ChunkFilePollRequest

    boundary = {"t": 1.0, "kind": "turn_resumed", "cause": "gateway_safe_restart"}
    assert project_gateway_stream_chunk(boundary) == ("", False)
    chunk_path = tmp_path / "req.chunks.jsonl"
    chunk_path.write_text(
        json.dumps(boundary) + "\n"
        + json.dumps({"kind": "assistant_commentary", "text": "续跑后的说明"}) + "\n",
        encoding="utf-8",
    )
    shown: list[str] = []
    typed: list[str] = []

    # 旧版 TUI 的 typed 消费者遇到不认识的 kind 按原合同返回 False，只能落到 legacy 文本投影。
    def old_consumer(event: dict) -> bool:
        typed.append(str(event.get("kind") or ""))
        return False

    chunks, visible, _offset = chat_gateway_client._poll_chunk_file(
        ChunkFilePollRequest(chunk_path, lambda chunk: shown.append(chunk) or True, 0, 0, 0, old_consumer)
    )

    assert typed == ["turn_resumed", "assistant_commentary"]
    assert (chunks, visible) == (2, 0)
    assert shown == ["续跑后的说明"]
    assert capsys.readouterr().err == ""
