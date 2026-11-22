"""HC65 真实进程验收。

在新建的 0700 证据目录下设置 HC65_ACCEPTANCE_EVIDENCE，再通过隔离解释器
运行本文件。每项样本使用独立 HOME、服务路径、工作目录和回环端口；信号
仅发送给本项启动的子进程。保留原始 PTY 输出、Gateway 日志和结构化事件。
"""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest


@pytest.fixture
def evidence(tmp_path):
    configured = os.environ.get("HC65_ACCEPTANCE_EVIDENCE")
    if not configured or os.name != "posix":
        pytest.skip("需要 POSIX 和 HC65_ACCEPTANCE_EVIDENCE 私有目录")
    parent = Path(configured).resolve(strict=True)
    assert parent.stat().st_uid == os.getuid() and parent.stat().st_mode & 0o077 == 0
    result = parent / tmp_path.name
    result.mkdir(mode=0o700)
    return result


def _event(directory, **fields):
    with (directory / "events.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(fields, ensure_ascii=False, default=str) + "\n")


def _wait_until(predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.03)
    raise AssertionError(f"等待 {timeout}s 后未观察到就绪条件")


def _command(*args):
    gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
    return [sys.executable, *gil, "-m", "agent_py_agent", *args]


@contextlib.contextmanager
def _child(command, directory, *, stdin=None, stdout=None, env, name):
    with (directory / f"{name}.log").open("wb") as log:
        process = subprocess.Popen(
            command, cwd=directory, env=env, close_fds=True, start_new_session=True,
            stdin=subprocess.DEVNULL if stdin is None else stdin,
            stdout=log if stdout is None else stdout, stderr=subprocess.STDOUT,
        )
        _event(directory, event="spawn", name=name, pid=process.pid)
        try:
            yield process
        finally:
            forced = process.poll() is None
            if forced:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=8)
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                remaining = 0
            else:
                remaining = 1
                os.killpg(process.pid, signal.SIGKILL)
            _event(directory, event="reaped", name=name, forced_cleanup=forced,
                   returncode=process.returncode, process_groups_remaining=remaining)
            assert remaining == 0


def _signal_and_wait(process, directory, sig, *, after_signal=None, pump=None):
    started = time.monotonic()
    process.send_signal(sig)
    try:
        if after_signal is not None:
            after_signal()
        deadline = started + 8
        if pump is not None:
            # 真实终端会一直读取输出。等待期间继续抽取 master，给子进程留出刷新与复位空间。
            while process.poll() is None and time.monotonic() < deadline:
                pump()
                time.sleep(0.01)
        return process.wait(timeout=max(0, deadline - time.monotonic()))
    finally:
        elapsed = time.monotonic() - started
        _event(directory, event="signal_waitpid", pid=process.pid, signal=sig.name,
               elapsed_seconds=elapsed, returncode=process.returncode)
        assert elapsed <= 8


@pytest.fixture
def expected_drain():
    return True


@pytest.fixture
def gateway(evidence, expected_drain):
    home = evidence / "home"
    agent_home = evidence / "agent-home"
    workspace = evidence / "workspace"
    for directory in (home, agent_home, workspace):
        directory.mkdir(mode=0o700)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    config = evidence / "agent.yaml"
    config.write_text(
        f'gateway_port: {port}\ngateway_bind_host: 127.0.0.1\ngateway_worker_process_count: 0\n'
        'enable_self_learning: false\nenable_plugins: false\nbusiness_spaces_enabled: false\n'
        'enable_tools: false\ngateway_user_inflight_limit: 1\n'
        f'my_agent_home: {agent_home}\n'
    )
    import agent_py_agent
    from agent_py_agent.agent.settings.config import load_config

    effective = load_config(config)
    assert (effective.gateway_bind_host, effective.gateway_port) == ("127.0.0.1", port)
    assert not effective.model_backend and not effective.api_base
    assert effective.gateway_worker_process_count == 0
    assert not effective.enable_tools
    assert effective.gateway_port != 8420
    env = {key: os.environ[key] for key in ("PATH", "LANG", "PYTHONPATH", "PYTHON_GIL") if key in os.environ}
    env["PYTHONPATH"] = os.pathsep.join((str(Path(agent_py_agent.__file__).resolve().parents[1]), env.get("PYTHONPATH", "")))
    env.update(HOME=str(home), MY_AGENT_HOME=str(agent_home), MY_AGENT_CONFIG=str(config),
               TERM="xterm-256color", XDG_CONFIG_HOME=str(home / ".config"), PYTHONNOUSERSITE="1",
               TMPDIR=str(evidence), XDG_CACHE_HOME=str(home / ".cache"), XDG_STATE_HOME=str(home / ".state"))
    with _child(_command("gateway", "run"), evidence, env=env, name="gateway") as process:

        def ready():
            if process.poll() is not None:
                pytest.fail(f"Gateway 进程提前退出，查看 {evidence / 'gateway.log'}")
            for path in agent_home.glob("**/gateway/gateway_state.json"):
                state = json.loads(path.read_text())
                if state.get("status") != "running" or state.get("pid") != process.pid:
                    continue
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=1) as response:
                        health = json.load(response)
                        if health.get("pid") == process.pid:
                            return path, health
                except OSError:
                    continue
            return None

        path, health = _wait_until(ready)
        assert json.loads(path.read_text()).get("worker_count", 0) == 0
        assert health["status"] == "running"
        expected_sha = os.environ.get("HC65_ACCEPTANCE_EXPECTED_SHA")
        if expected_sha:
            assert health["build_identity"]["git_sha"] == expected_sha
        _event(evidence, event="ready", health=health, port=port, state=path)
        yield process, env, workspace, path, effective
        if process.poll() is None:
            assert _signal_and_wait(process, evidence, signal.SIGTERM) == (0 if expected_drain else 2)
        if expected_drain:
            _assert_gateway_drained(path, evidence)


def _assert_gateway_drained(path, evidence):
    state = json.loads(path.read_text())
    _event(evidence, event="gateway_final", state=state)
    assert state["status"] == "stopped"
    assert "drain_complete=true" in (evidence / "gateway.log").read_text()


def test_gateway_drained_term_waitpid(gateway):
    process, _, _, path, _ = gateway
    assert json.loads(path.read_text())["pid"] == process.pid


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP"])
def test_real_tui_restores_terminal(gateway, evidence, sig):
    import errno
    import fcntl
    import pty
    import struct
    import termios

    _, env, workspace, _, _ = gateway
    master, slave = pty.openpty()
    raw = bytearray()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
        before = termios.tcgetattr(slave)
        os.set_blocking(master, False)

        def read_terminal():
            while True:
                try:
                    chunk = os.read(master, 65536)
                    if not chunk:
                        break
                    raw.extend(chunk)
                except BlockingIOError:
                    break
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
            return raw

        with _child(_command("chat", "--gateway", "--dir", str(workspace)), evidence,
                    stdin=slave, stdout=slave, env=env, name="tui") as process:
            def interactive():
                output = read_terminal()
                return b"\x1b[?1049h" in output and termios.tcgetattr(slave) != before

            _wait_until(interactive)
            active = termios.tcgetattr(slave)
            boundary = len(raw)
            signum = getattr(signal, sig)
            code = _signal_and_wait(process, evidence, signum, pump=read_terminal)
            output = read_terminal()[boundary:]
            restored = termios.tcgetattr(slave)
            modes = (1000, 1002, 1003, 1005, 1006, 1015, 2004, 1049)
            released = [mode for mode in modes if f"\x1b[?{mode}l".encode() in output]
            cursor_visible = b"\x1b[?25h" in output
            _event(evidence, event="termios", before=before, active=active, after=restored,
                   released_modes=released, cursor_visible=cursor_visible)
            assert restored == before
            assert released == list(modes)
            assert cursor_visible
            assert code == 128 + signum
    finally:
        (evidence / "tui.raw").write_bytes(raw)
        os.close(master)
        os.close(slave)


def _thin_client(gateway):
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    _, env, workspace, _, config = gateway
    return GatewayChatClientAgent(None, config, workspace, [workspace], home_paths(env["MY_AGENT_HOME"]))


def test_real_client_thread_reset_and_model_selection(gateway, evidence):
    from uuid import uuid4

    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.cli.chat_parts.control_runtime import (
        ChatControlExecution,
        ChatControlState,
        execute_chat_control,
    )

    agent = _thin_client(gateway)
    session = "hc65-wire-session"
    profile = str(uuid4())
    added = agent.request_models(session_id=session, operation="add", payload={
        "profile_id": profile,
        "profile": {
            "model_backend": "anthropic_compatible", "model_name": "acceptance",
            "api_base": "http://127.0.0.1:1", "api_key": "hc65-unused-placeholder",
            "model_context_window_tokens": 96000,
        },
    })
    selected = agent.request_models(session_id=session, operation="select", payload={"profile_id": profile})
    before = agent.request_models(session_id=session, operation="list")
    reset = execute_chat_control(
        ChatControlExecution(agent, True, ChatControlState(False, 0, "", 0.0, session)),
        parse_conversation_control("/new"),
    )
    after = agent.request_models(session_id=session, operation="list")
    _event(evidence, event="model_reset", added=added, selected=selected, before=before, reset=reset.to_dict(), after=after)
    assert added["ok"] and selected["ok"] and before["ok"] and after["ok"]
    assert selected["selected"] == before["selected"] == profile
    assert reset.ok and reset.details["binding_confirmed"]
    assert reset.details["predecessor_thread_id"] == before["thread_id"]
    assert reset.details["thread_id"] == after["thread_id"]
    assert before["thread_id"] and after["thread_id"] and after["thread_id"] != before["thread_id"]


def test_real_read_artifact_during_sustained_appends(evidence):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.common.tool_output_paths import tool_output_root
    from agent_py_agent.agent.memory_archive.artifact.offset_index import ARTIFACT_OFFSET_MIN_BYTES
    from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
        ExternalizeToolOutputRequest,
        externalize_tool_output_record,
    )
    from agent_py_agent.agent.tooling.artifact import ReadArtifactTool

    root = evidence / "artifact-workspace"
    root.mkdir(mode=0o700)
    content = "abcdef中文" * 256

    def publish(call_id):
        return externalize_tool_output_record(ExternalizeToolOutputRequest(
            root=root, tool="hc65_fixture", call_id=call_id, output=content,
            ok=True, run_id="run-hc65", min_chars=10,
        ))

    initial = publish("anchor")
    assert initial["artifact_ref"]
    index = tool_output_root(root) / "index.jsonl"
    with index.open("ab") as handle:
        note = "x" * 1000
        for sequence in range(ARTIFACT_OFFSET_MIN_BYTES // len(note) + 1):
            handle.write((json.dumps({"call_id": f"historical-{sequence}", "note": note}) + "\n").encode())
    writer_started = Event()
    stop = Event()
    writes = 0

    def append():
        nonlocal writes
        while not stop.is_set():
            publish(f"append-{writes}")
            writes += 1
            writer_started.set()
            stop.wait(0.10)

    tool = ReadArtifactTool(root)
    samples = []
    pending_samples = []

    def read():
        started = time.monotonic()
        result = tool.execute({"artifact_ref": "run-hc65:anchor", "offset": 2, "max_chars": 6})
        elapsed = time.monotonic() - started
        payload = json.loads(result.output)
        if not result.ok:
            assert payload["index_state"] in {"initializing", "saturated"}, payload
            assert payload["reads_artifact_body"] is False and payload["retry_after_ms"] > 0
            pending_samples.append({"elapsed_seconds": elapsed, **payload})
            time.sleep(payload["retry_after_ms"] / 1000)
            return False
        assert payload["content"] == content[2:8] and payload["content_hash_verified"], payload
        samples.append(elapsed)
        return True

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(append)
        try:
            assert writer_started.wait(10)
            # 冷构建允许诚实的初始化回执，随后必须在写者仍活动时读出真实正文。
            _wait_until(read, timeout=20)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                read()
                time.sleep(0.05)
        finally:
            stop.set()
            writer.result(timeout=10)
            _event(evidence, event="artifact", writes=writes, samples_seconds=samples,
                   pending_reads=pending_samples, index_bytes=index.stat().st_size,
                   threshold_bytes=ARTIFACT_OFFSET_MIN_BYTES)
    assert writes >= 5 and len(samples) >= 5


def test_original_create_subagents_over_mixed_owner_roots(evidence):
    from dataclasses import asdict, replace

    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.model_task import SubAgentTask
    from agent_py_agent.agent.subagents.services.persistence import owner_capacity
    from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

    agent_home = evidence / "subagent-home"
    roots = agent_home / "owners" / "local" / "main" / "workspace" / "runtime" / "workspaces"
    lock_only = roots / "lock-only-project" / "subagents"
    lock_only.mkdir(mode=0o700, parents=True)
    (lock_only / ".create-subagents.guard.lock").touch(mode=0o600)
    legacy_paths = []
    for run_id, state in (("legacy-active", "RUNNING"), ("legacy-closed", "DONE")):
        path = roots / "legacy-project" / "subagents" / run_id / "task.json"
        path.parent.mkdir(mode=0o700, parents=True)
        path.write_text(json.dumps(asdict(SubAgentTask(
            id=run_id, goal="早期子代理记录", thought="", plan=[],
            root_id="legacy-root", parent_id="legacy-root", status=state,
        ))))
        legacy_paths.append(path)
    assert not (lock_only / ".run-index.sqlite3").exists()

    agents = []
    for project in ("active-project", "new-project"):
        root = evidence / project
        root.mkdir(mode=0o700)
        config = AgentConfig(
            model_backend="echo", max_subagents=100, subagent_hierarchy_max_children_per_tool_call=0,
            my_agent_home=str(agent_home), access_mode="full-access", enable_self_learning=False,
        )
        agent = SimpleAgent(config, root)
        agent.owner_policy = replace(agent.owner_policy, max_subagents=3)
        agents.append(agent)

    active, requester = agents

    def create(agent, *goals):
        result = CreateSubagentsTool(agent).execute({
            "items": [{"goal": goal} for goal in goals], "defer_start": True,
        })
        _event(evidence, event="create_subagents", goals=goals, ok=result.ok,
               error_code=result.error_code, effect_outcome=result.effect_outcome, output=result.output)
        return result

    refused = create(requester, "冷覆盖第一项", "冷覆盖第二项", "冷覆盖第三项")
    assert not refused.ok and refused.effect_outcome == "not_started"
    assert refused.error_code in {"SUBAGENT_CAPACITY_EXCEEDED", "SUBAGENT_CAPACITY_UNAVAILABLE"}

    assert hasattr(owner_capacity, "maintain_owner_capacity"), "基线没有正式 owner 容量维护入口"
    owner_capacity.maintain_owner_capacity(requester.subagents)

    def covered():
        counts = []
        for agent in agents:
            try:
                counts.append(owner_capacity.owner_active_count(agent.subagents))
            except owner_capacity.OwnerCapacityUnavailable:
                return None
        assert counts == [1, 1], counts
        return SubagentRunIndex(lock_only, read_only=True).readiness()["complete"]

    _wait_until(covered, timeout=30)
    _event(evidence, event="owner_coverage", legacy_active=1, legacy_closed=1, lock_only=1)
    assert create(active, "已经正式登记的活跃工作").ok
    refused = create(requester, "试图超额的第一项", "试图超额的第二项")
    assert refused.error_code == "SUBAGENT_CAPACITY_EXCEEDED" and refused.effect_outcome == "not_started"
    assert create(requester, "使用应保留的最后一席").ok
    overflow = create(active, "超额追加")
    assert not overflow.ok and overflow.error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    assert overflow.effect_outcome == "not_started"
    assert all(path.is_file() for path in legacy_paths)


@pytest.mark.parametrize("expected_drain", [True, False], ids=["timely", "past_budget"])
def test_gateway_term_with_real_inflight_request(gateway, evidence, expected_drain):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    from uuid import uuid4

    from agent_py_agent.agent.gateway_parts.durable_commit import (
        TERMINAL_COMMIT_TOKEN,
        terminal_confirmation_path,
    )

    entered = Event()
    delivered = Event()
    user_text = "HC65 test: return the isolated response."
    response_text = "isolated reply"
    generations = []
    unexpected = []

    class HeldModelResponse(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            user_messages = [item.get("content") for item in request.get("messages", []) if item.get("role") == "user"]
            if self.path != "/v1/chat/completions" or not any(user_text in str(text) for text in user_messages):
                unexpected.append(self.path)
                _event(evidence, event="unexpected_model_request", path=self.path, purpose="non_user_generation")
                self.send_error(422)
                return
            generations.append(request.get("model"))
            _event(evidence, event="local_model_generation", model=request.get("model"), stream=request.get("stream"))
            entered.set()
            if not delivered.wait(20):
                self.send_error(504)
                return
            chunks = [
                {"id": "fixture", "choices": [{"delta": {"role": "assistant", "content": response_text},
                                              "index": 0, "finish_reason": None}]},
                {"id": "fixture", "choices": [{"delta": {}, "index": 0, "finish_reason": "stop"}]},
            ]
            if request.get("stream"):
                mime = "text/event-stream"
                data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            else:
                mime = "application/json"
                data = json.dumps({
                    "id": "fixture", "choices": [{"message": {"role": "assistant", "content": response_text},
                                                  "index": 0, "finish_reason": "stop"}],
                })
            body = data.encode()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, format, *args):
            _event(evidence, event="local_model_http", message=format % args)

    with ThreadingHTTPServer(("127.0.0.1", 0), HeldModelResponse) as server:
        serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, name="local-model-fixture")
        serving.start()
        try:
            process, _, root, state_path, _ = gateway
            agent = _thin_client(gateway)
            session, profile = "hc65-held-response", str(uuid4())
            added = agent.request_models(session_id=session, operation="add", payload={
                "profile_id": profile,
                "profile": {
                    "model_backend": "openai_compatible", "model_name": "hc65-transport-fixture",
                    "api_base": f"http://127.0.0.1:{server.server_port}/v1",
                    "api_key": "hc65-unused-placeholder", "model_context_window_tokens": 96000,
                },
            })
            selected = agent.request_models(session_id=session, operation="select", payload={"profile_id": profile})
            assert added["ok"] and selected["ok"], (added, selected)
            status, reply = agent.post_gateway_json("/ask", {
                "goal": user_text, "conversation_id": session,
                "workspace": {"cwd": str(root), "roots": [str(root)]},
            }, timeout=5)
            _event(evidence, event="ask", http_status=status, reply=reply)
            assert status in (200, 202)
            assert entered.wait(20), reply
            assert not delivered.is_set()
            request_id = reply["request_id"]
            assert request_id and Path(request_id).name == request_id
            service = state_path.parent
            processing = service / "requests" / "processing" / f"{request_id}.json"
            identity_fields = ("id", "execution_attempt_id", "lease_epoch", "lease_owner")
            before = json.loads(processing.read_text())
            assert all(before.get(key) for key in identity_fields)
            _event(evidence, event="inflight_before_signal", request_id=request_id,
                   claim={key: before[key] for key in identity_fields})
            queued = None
            if not expected_drain:
                queued_status, queued_reply = agent.post_gateway_json("/ask", {
                    "goal": "HC65 test: queued text must not enter provider.",
                    "conversation_id": session,
                    "workspace": {"cwd": str(root), "roots": [str(root)]},
                }, timeout=5)
                queued_id = queued_reply.get("request_id")
                _event(evidence, event="ask_queued_before_stop", http_status=queued_status, reply=queued_reply)
                assert queued_status == 202 and queued_id and Path(queued_id).name == queued_id
                assert queued_id != request_id
                queued = service / "requests" / "pending" / f"{queued_id}.json"
                assert queued.is_file()

            def release_response():
                stop_request = state_path.with_name("gateway_stop.request")

                def observed_signal():
                    if not stop_request.is_file():
                        return None
                    payload = json.loads(stop_request.read_text())
                    signal_fact = payload.get("signal", {})
                    if signal_fact.get("pid") == process.pid and signal_fact.get("name") == "SIGTERM":
                        return signal_fact
                    return None

                mark = _wait_until(observed_signal, timeout=2)
                _event(evidence, event="gateway_signal_observed", signal=mark)
                if expected_drain:
                    # 等原 Gateway 主循环有机会消费停止标记，避免仅测到信号处理前已经返回的调用。
                    time.sleep(0.30)
                    _event(evidence, event="local_model_released", released_at=time.time())
                    delivered.set()

            code = _signal_and_wait(process, evidence, signal.SIGTERM, after_signal=release_response)
            terminal = service / "requests" / "terminal" / f"{request_id}.json"
            response = service / "responses" / f"{request_id}.json"
            if not expected_drain:
                state = json.loads(state_path.read_text())
                durable = json.loads(processing.read_text()) if processing.is_file() else None
                queued_after = json.loads(queued.read_text()) if queued.is_file() else None
                _event(evidence, event="inflight_unsettled", request_id=request_id, state=state,
                       durable=durable, queued=queued_after, terminal_exists=terminal.is_file(),
                       response_exists=response.is_file(), unexpected_provider_requests=unexpected)
                assert code == 2 and not delivered.is_set()
                _assert_owned_drain_expiry(state, durable, before, identity_fields)
                assert not terminal.exists() and not response.exists()
                assert not terminal_confirmation_path(terminal).exists()
                assert queued_after and queued_after["id"] == queued.stem
                assert not queued_after.get("execution_attempt_id") and not queued_after.get("started_at")
                assert generations == ["hc65-transport-fixture"] and not unexpected
                return
            assert code == 0
            confirmation_path = terminal_confirmation_path(terminal)
            assert terminal.is_file() and response.is_file() and confirmation_path.is_file()
            canonical = json.loads(terminal.read_text())
            confirmation = json.loads(confirmation_path.read_text())
            receipt = json.loads(response.read_text())
            _event(evidence, event="inflight_terminal", request_id=request_id, terminal=terminal,
                   response=response, receipt=receipt, terminal_commit=confirmation)
            assert generations == ["hc65-transport-fixture"]
            assert canonical["request_id"] == receipt["id"] == confirmation["request_id"] == request_id
            assert canonical[TERMINAL_COMMIT_TOKEN] == confirmation[TERMINAL_COMMIT_TOKEN]
            assert canonical[TERMINAL_COMMIT_TOKEN]
            assert canonical["status"] == receipt["status"] == "done", receipt
            assert canonical["terminal_response"]["response"].strip() == receipt["response"].strip() == response_text
            assert canonical["terminal_response"]["ok"] and receipt["ok"], receipt
        finally:
            delivered.set()
            server.shutdown()
            serving.join(timeout=5)
            assert not serving.is_alive()


def _assert_owned_drain_expiry(state, durable, before, identity_fields):
    from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest

    assert state["status"] == "failed" and state["error_code"] == "GATEWAY_DRAIN_INCOMPLETE"
    assert state["termination_kind"] == "drain_incomplete" and state["exit_code"] == 2
    assert state["side_effect_state"] == "unknown"
    cleanup = state["cleanup_result"]
    assert cleanup["drain_complete"] is False
    assert durable and durable["status"] == "processing" and not durable.get("cancel_requested")
    assert all(durable[key] == before[key] for key in identity_fields)
    reason = "foreground_turn_unsettled"
    digest = refs_digest([{
        "reason": reason, "ref": before["id"],
        "execution_attempt_id": before["execution_attempt_id"], "lease_epoch": before["lease_epoch"],
        "side_effect_state": "unknown",
    }])
    assert any(
        ref.get("reason") == reason and ref.get("count") == 1 and ref.get("digest") == digest
        for ref in cleanup["unresolved_operation_refs"]
    ), cleanup
