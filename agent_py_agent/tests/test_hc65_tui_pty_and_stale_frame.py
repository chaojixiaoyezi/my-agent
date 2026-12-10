"""隔离 PTY 运行真实界面，并通过真实 Gateway 的 HTTP 验证同步故障来源。"""

from __future__ import annotations

import errno
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time

import pytest

from agent_py_agent.cli.chat_parts.tui_terminal import TERMINAL_RESET

_CHILD = """
import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.cli.chat_parts import tui
from agent_py_agent.cli.chat_parts.tui_params import TuiRunParams

os.write(1, b"fixture-child-imported")

root, phase = Path(sys.argv[1]), sys.argv[2]
config = AgentConfig(
    session_workspace=str(root / "sessions"), my_agent_home=str(root / "home"),
    gateway_port=int(sys.argv[3]), gateway_per_user_owner_scoping=False,
)
agent = SimpleNamespace(config=config, root=root)
params = TuiRunParams(
    agent=agent, args=SimpleNamespace(memory_limit=None), use_gateway=False,
    paths=None, runtime_inject=[], prompt_files=[], conversation_history=[],
    history_lock=threading.Lock(), jobs=queue.Queue(), state_lock=threading.Lock(),
    is_running_ref=[False], pending_jobs_ref=[0], shutting_down_ref=[False],
    running_prompt_ref=[""], running_request_id_ref=[""], running_started_at_ref=[0.0],
    last_token_estimate_ref=[0], build_history_context=lambda: "",
    session_manager=SimpleNamespace(touch_session=lambda *a, **k: None),
    current_session_id="hc65-pty",
)

def start_fixture_workers(*, params):
    if phase == "stream":
        adapter = params.tui_runtime.begin_turn("hc65-long-stream")
        def stream():
            index = 0
            while not params.stop_event.wait(0.03):
                index += 1
                adapter.write_model(f"public-stream-progress-{index} ", public_stream=True)
        threading.Thread(target=stream, daemon=True).start()
    elif phase == "partial":
        raise AssertionError("收到退出信号后仍启动了 worker")
    elif phase == "notices":
        def wait_for_notices():
            client = GatewayChatClientAgent(None, config, root, [root], home_paths(root / "home"))
            client.request_background_notices("hc65-pty", after=0)
        threading.Thread(target=wait_for_notices, daemon=True).start()

tui._start_worker_threads = start_fixture_workers

if phase == "partial":
    make_app = tui._make_tui_app
    def pause_before_loop(**kwargs):
        app = make_app(**kwargs)
        os.write(1, b"fixture-partial-init")
        time.sleep(0.5)
        return app
    tui._make_tui_app = pause_before_loop

import signal
previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
result = tui.run_tui(params=params)
assert all(signal.getsignal(sig) == handler for sig, handler in previous.items())
sys.exit(result)
"""


@pytest.fixture
def isolated_gateway(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                         gateway_per_user_owner_scoping=False)
    agent = SimpleAgent(config, tmp_path / "workspace")
    gateway = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / "gateway"),
                                params=GatewayHTTPServerParams(agent=agent))
    gateway.start()
    agent.config.gateway_port = gateway.server.server_port
    try:
        yield agent
    finally:
        gateway.stop()


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX PTY")
@pytest.mark.parametrize(
    ("phase", "first_signal"),
    [("idle", "SIGTERM"), ("stream", "SIGHUP"), ("notices", "SIGTERM"),
     ("partial", "SIGHUP"), ("normal", None)],
)
def test_tui_signal_reattaches_terminal_without_leaking_mouse_bytes(tmp_path, phase, first_signal, request, monkeypatch):
    import pty
    import termios

    master, slave = pty.openpty()
    process = None
    observed = bytearray()
    waiting = threading.Event()
    release = threading.Event()
    port = 0
    try:
        if phase == "notices":
            from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler

            owner = request.getfixturevalue("isolated_gateway")
            port = owner.config.gateway_port
            send_payload = GatewayHTTPHandler._send_payload

            def hold_notices(handler, status, content_type, body):
                if handler.path == "/client/notices" and status == 200:
                    waiting.set()
                    release.wait(10)
                return send_payload(handler, status, content_type, body)

            monkeypatch.setattr(GatewayHTTPHandler, "_send_payload", hold_notices)

        termios.tcsetwinsize(slave, (35, 120))
        original = termios.tcgetattr(slave)
        process = subprocess.Popen(
            [sys.executable, "-c", _CHILD, str(tmp_path), phase, str(port)],
            stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
            env={**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1"},
        )

        def pump():
            if select.select([master], [], [], 0.05)[0]:
                try:
                    observed.extend(os.read(master, 65536))
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise

        def read_until(marker, deadline):
            while marker not in observed and time.monotonic() < deadline:
                pump()
                if process.poll() is not None:
                    break
            assert marker in observed, observed[-2500:].decode("utf-8", "replace")

        phase_marker = {
            "partial": b"fixture-partial-init",
            "stream": b"public-stream-progress-1",
        }.get(phase, b"\x1b[?1006h")
        # 新解释器启动与导入 TUI 栈在 CI 负载下可远超 8 秒（子进程此前不输出任何字节）。先等子进程报告导入完成
        #   （上限只防挂起；子进程退出即停），8 秒只计从导入完成到阶段标记的 TUI 构造与就绪。
        read_until(b"fixture-child-imported", time.monotonic() + 40)
        read_until(phase_marker, time.monotonic() + 8)
        if phase != "partial":
            assert not termios.tcgetattr(slave)[3] & termios.ICANON
        if phase == "notices":
            assert waiting.wait(5), "认证通知请求未进入 Gateway"
        if first_signal is not None:
            signum = getattr(signal, first_signal)
            process.send_signal(signum)
            expected = 128 + signum
        else:
            os.write(master, b"/exit\r")
            expected = 0

        read_until(TERMINAL_RESET.encode(), time.monotonic() + 5)
        if first_signal is not None:
            # 第二个信号和最后一条终端鼠标报告都在复原期间进入真实 PTY。
            process.send_signal(signal.SIGTERM)
        os.write(master, b"\x1b[<35;43;2M")
        # 真实终端持续读取，进程不会因最后的恢复提示填满 PTY 输出缓冲区而阻塞。
        deadline = time.monotonic() + 5
        while process.poll() is None and time.monotonic() < deadline:
            pump()
        assert process.poll() == expected, observed[-2500:].decode("utf-8", "replace")
        assert termios.tcgetattr(slave) == original
        # 换行使任何残留的 canonical 输入可读，模拟 shell 取下一条命令。
        os.write(master, b"echo shell-ready\r")
        assert select.select([slave], [], [], 1)[0]
        assert os.read(slave, 4096) == b"echo shell-ready\n"
    finally:
        release.set()
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)
        os.close(slave)


def test_authenticated_poll_provenance_retains_cursors_until_recovery(isolated_gateway, monkeypatch):
    from agent_py_agent.agent.conversation.background_transcript import (
        TranscriptSource,
        append_background_transcript_event,
    )
    from agent_py_agent.agent.gateway_parts import http_handlers
    from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPHandler
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
    from agent_py_agent.cli.chat_parts import tui_threading as polling
    from agent_py_agent.cli.chat_parts.tui_block_renderer import (
        TuiRenderContext,
        render_tui_snapshot,
    )
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    agent = isolated_gateway
    config = agent.config
    session = "hc65-notices"
    thread_id = agent.conversation_store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel": "chat",
        "channel_conversation_id": session, "channel_user_id": "local-agent",
    }).thread_id
    client = object.__new__(GatewayChatClientAgent)
    client.config = config
    client.home_paths = agent.home_paths
    runtime = TuiRuntime(session)
    fault = [""]
    original = GatewayHTTPHandler._send_payload
    saw_request = threading.Event()
    release_response = threading.Event()

    def send(handler, status, content_type, body):
        if handler.path == "/client/notices" and status == 200:
            if fault[0] == "timeout":
                saw_request.set()
                release_response.wait(10)
            if fault[0] == "busy":
                return http_handlers.send_gateway_lock_busy(handler)
            if fault[0] == "view":
                payload = json.loads(body.decode("utf-8"))
                payload["view_errors"] = [{"view": "subagents", "error_code": "SUBAGENT_VIEW_UNAVAILABLE"}]
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return original(handler, status, content_type, body)

    monkeypatch.setattr(GatewayHTTPHandler, "_send_payload", send)
    reports = []
    cursors = [0]
    seen = set()
    try:
        def consume():
            return polling._consume_background_notices(client, session, runtime, [None], seen, cursors,
                                                       on_report=reports.append)

        assert consume()
        assert runtime.background_message_thread_id == thread_id
        bound = polling._capture_background_poll_state(runtime, cursors)

        fault[0] = "timeout"
        assert not consume()
        assert saw_request.is_set()
        release_response.set()
        timeout = reports[-1].observation()
        assert (timeout.source, timeout.http_status, timeout.reason) == ("transport", 0, "TimeoutError")
        assert timeout.elapsed_ms >= 5000
        assert polling._capture_background_poll_state(runtime, cursors) == bound

        fault[0] = "busy"
        assert not consume()
        busy = reports[-1].observation()
        assert (busy.source, busy.http_status, busy.route) == ("http", 503, "/client/notices")
        assert polling._capture_background_poll_state(runtime, cursors) == bound

        agent.conversation_store.messages.append({
            "thread_id": thread_id, "role": "assistant", "content": "authenticated recovery",
            "metadata": {"background_delivery_reason": "root_subagents_terminal", "assistant_part_id": "final"},
        })
        event_seq = append_background_transcript_event(
            agent, source=TranscriptSource(thread_id, "task-id", "request-id"),
            kind="thinking_completed", phase="completed", block_id="proof", payload={"text": "progress"},
        )
        fault[0] = "view"
        assert not consume()
        advanced = polling._capture_background_poll_state(runtime, cursors)
        assert advanced[1] > bound[1] and advanced[2] == event_seq > bound[2]
        partial = reports[-1].observation()
        assert (partial.source, partial.http_status, partial.view, partial.reason) == (
            "view", 200, "subagents", "SUBAGENT_VIEW_UNAVAILABLE",
        )
        assert runtime.publish_background_sync_observation(partial)
        assert runtime.store.snapshot().background_sync_observation == partial
        assert runtime.store.snapshot().background_sync_failed
        frame = render_tui_snapshot(runtime.store.snapshot(), TuiRenderContext(
            width=100, background_sync_failed=True, background_sync_observation=partial,
        ))
        assert "子代理列表刷新失败" in "".join(fragment[1] for fragment in frame.footer)

        fault[0] = ""
        assert consume()
        assert runtime.publish_background_sync_status(ok=True)
        assert runtime.store.snapshot().background_sync_observation is None
        assert not runtime.store.snapshot().background_sync_failed
        assert polling._capture_background_poll_state(runtime, cursors) == advanced
    finally:
        release_response.set()


def test_long_stream_metrics_advance_with_bounded_live_cache():
    from dataclasses import replace

    from agent_py_agent.cli.chat_parts.tui_block_renderer import (
        TuiBlockRenderCache,
        TuiRenderContext,
    )
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    runtime = TuiRuntime("long-stream")
    adapter = runtime.begin_turn("active-request")
    cache = TuiBlockRenderCache(max_entries=2, max_chars=1024)
    for index in range(120):
        assert adapter.write_model("progress ", public_stream=True)
        snapshot = runtime.store.snapshot()
        block = next(block for block in snapshot.active_blocks if block.role == "assistant")
        context = TuiRenderContext(width=80, now=snapshot.status.started_at + 3600 + index)
        rendered = cache.render(block, context)
        assert snapshot.status.phase == "running"
        assert snapshot.status.output_tokens == 3 * (index + 1)
        assert cache.stats().entries <= 2
        if index == 20:
            narrow = cache.render(block, replace(context, width=25))
            assert narrow != rendered

    # 即使稳定消息窗口没变化，活动块的缓存被逐出时也释放其索引。
    for index in range(30):
        cache.render(replace(block, block_id=f"other-stream-{index}"), context)
    assert len(cache._live_last_key) == len(cache._live_last_at) <= cache.stats().entries <= 2


def test_approval_heartbeat_cadence_and_failure_leave_notice_read_healthy(monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.agent_tool_approval import (
        AGENT_TOOL_APPROVAL_CONSUMER_LEASE_SECONDS,
    )
    from agent_py_agent.cli.chat_parts import tui_threading as polling

    interval = AGENT_TOOL_APPROVAL_CONSUMER_LEASE_SECONDS / 2
    frames = [(0, False, 0), (0.5, False, 0), (1, True, 0), (1.5, True, 0),
              (interval + 0.9, True, 0), (interval + 1, True, 0), (interval + 1.25, True, 1)]
    index = [0]
    events = []
    health = []

    def instant():
        return frames[index[0]][0]

    def renew(session):
        events.append(("renew", instant(), session))
        if instant() == 0:
            raise TimeoutError
        return {"ok": True, "state": "renewed"}

    def consume(*args, **kwargs):
        events.append(("read", instant(), args[1]))
        return True

    runtime = SimpleNamespace(
        conversation_reset_generation=0,
        has_active_background_task=lambda: frames[index[0]][1],
        publish_background_sync_status=lambda *, ok: health.append(ok),
    )

    def wait(_delay):
        index[0] += 1
        if index[0] >= len(frames):
            return True
        runtime.conversation_reset_generation = frames[index[0]][2]
        return False

    agent = SimpleNamespace(renew_agent_approval_consumer=renew, request_background_notices=lambda: None)
    stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    monkeypatch.setattr(polling.time, "monotonic", instant)
    monkeypatch.setattr(polling, "_consume_background_notices", consume)
    polling._background_notice_loop(stop, agent, "approval-scope", runtime, [None])

    assert events[0:2] == [("renew", 0, "approval-scope"), ("read", 0, "approval-scope")]
    assert [when for kind, when, _ in events if kind == "renew"] == [0, 1, interval + 1, interval + 1.25]
    assert [when for kind, when, _ in events if kind == "read"] == [frame[0] for frame in frames]
    assert health == [True] * len(frames)


def test_embedded_approval_projection_is_readonly_and_renews_separately(isolated_gateway):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation import agent_tool_approval as approval
    from agent_py_agent.cli.chat_parts import tui_threading as polling
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    agent = isolated_gateway
    binding = (0, "captured-thread", "captured-root")
    directory = approval._approval_root(agent, binding[2])
    view = SimpleNamespace(workspace_task_id=binding[2])
    runtime = TuiRuntime("embedded-approval")
    publish = polling._prepare_local_agent_permissions(agent, view, runtime)
    assert callable(publish)
    publish()
    assert not directory.exists()

    polling._renew_local_approval_consumer(polling._ApprovalConsumerHeartbeat(), binding, True, agent)
    assert approval._consumer_seen_at(directory, binding[2]) > 0
