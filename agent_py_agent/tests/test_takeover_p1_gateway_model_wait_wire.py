"""用回环 provider 的实际请求检验 Gateway 原认领在模型等待中的寿命。"""
from __future__ import annotations

import json
import multiprocessing
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
from agent_py_agent.tests.kept_helpers import kept_json

_HELD = "wire-hold-owner-a"
_FREE = "wire-free-owner-b"
_LATE = "wire-provider-late-answer"
_REPLY = "wire-owner-b-answer"
_TOOL = "wire-tool-effect-case"
_EFFECT = "wire-effect.txt"
_WAIT_SECONDS = 18
_START_SECONDS = 45
_OWNER_READY_SECONDS = 300
_PROCESS_READY_SECONDS = 1500
_OWNER_READY_PROMPT = "wire-fixture-owner-initialization"
_PROBE_TOOL = "my_agent_capability_probe"
_OWNER_A_MODEL = "wire-local-wire-a"


def _until(check, label, *, seconds=_WAIT_SECONDS, poll_interval=0.025):
    end = time.monotonic() + seconds
    last = None
    while time.monotonic() < end:
        last = check()
        if last:
            return last
        time.sleep(poll_interval)
    pytest.fail(f"未观察到 {label}，末次值 {last!r}")


class _LoopbackProvider:
    def __init__(self, event_path, *, late_tool=False, tool_round=False):
        self.event_path = event_path
        self.late_tool = late_tool
        self.tool_round = tool_round
        self.allow_followup = threading.Event()
        self.preparing = threading.Event()
        self.preparing.set()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.other_entered = threading.Event()
        self.unwind_entered = threading.Event()
        self.release_unwind = threading.Event()
        self.lock = threading.Lock()
        self.prompts = []
        self.events = []

    def _record(self, stage, **facts):
        event = {"stage": stage, "monotonic_ns": time.monotonic_ns(), **facts}
        self.events.append(event)
        with self.event_path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def owner_ready(self, owner, request_id):
        with self.lock:
            self._record("fixture_owner_ready", owner=owner, request_id=request_id)

    def fixture_ready(self):
        with self.lock:
            self._record("fixture_ready")
            self.preparing.clear()

    def release_endpoint(self, reason):
        with self.lock:
            if not self.release.is_set():
                self._record("release", reason=reason)
                self.release.set()

    def business_entered(self, held, payload):
        with self.lock:
            self.prompts.append((held, payload))
            self._record("endpoint_entered", model=payload["model"], held=held)
        if held:
            self.entered.set()
        else:
            self.other_entered.set()

    def business_exited(self, held, model, reason):
        with self.lock:
            self._record("endpoint_exit", model=model, held=held, reason=reason)
        if held:
            self.finished.set()

    def gateway_terminal(self, model, request_id):
        with self.lock:
            return self._record("gateway_terminal", model=model, request_id=request_id)

    def handler(self):
        probe = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                user = next(message for message in reversed(payload["messages"]) if message.get("role") == "user")
                body = json.dumps(user, ensure_ascii=False)
                tools = {item["function"]["name"] for item in payload.get("tools", ())}
                probe_request = tools == {_PROBE_TOOL}
                business_request = not probe_request and not probe.preparing.is_set()
                owner_a = business_request and payload["model"] == _OWNER_A_MODEL and not probe.allow_followup.is_set()
                tool_case = owner_a and probe.tool_round
                returned_tool = tool_case and any(msg.get("role") == "tool" for msg in payload["messages"])
                held = not probe_request and owner_a and (not tool_case or returned_tool)
                if business_request:
                    probe.business_entered(held, payload)
                if held and not probe.release.wait(35):
                    try:
                        self.send_error(503)
                    finally:
                        probe.business_exited(held, payload["model"], "fixture_wait_timeout")
                    return
                delta = {"role": "assistant", "content": _LATE if held else _REPLY}
                finish = "stop"
                if probe_request:
                    nonce = re.search(r"nonce ([a-f0-9]{16})", body)
                    assert nonce is not None, body
                    name, arguments = _PROBE_TOOL, {"nonce": nonce[1]}
                elif (tool_case and not returned_tool) or (held and probe.late_tool):
                    assert "write_file" in tools
                    name = "write_file"
                    arguments = {"path": _EFFECT, "mode": "append", "content": "once\n"}
                else:
                    name = None
                if name:
                    delta = {"role": "assistant", "tool_calls": [{
                        "index": 0, "id": f"call_wire_{name}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }]}
                    finish = "tool_calls"
                chunk = {
                    "id": f"chatcmpl-wire-{uuid4()}", "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                exit_reason = "response_sent"
                try:
                    self.send_response(200)
                    if payload.get("stream"):
                        self.send_header("Content-Type", "text/event-stream")
                        response = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
                    else:
                        self.send_header("Content-Type", "application/json")
                        chunk["object"] = "chat.completion"
                        chunk["choices"] = [{"index": 0, "message": delta, "finish_reason": finish}]
                        response = json.dumps(chunk).encode()
                    self.end_headers()
                    self.wfile.write(response)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # 停止已断开真实连接时，端点仍完成原物理尝试。
                    exit_reason = "client_disconnected"
                finally:
                    if business_request:
                        probe.business_exited(held, payload["model"], exit_reason)

            def log_message(self, *_args):
                return

        return Handler


class _GatewayWire:
    def __init__(self, port, token, paths):
        self.port = port
        self.token = token
        self.paths = paths

    def request(self, owner, method, path, payload=None, *, timeout=5):
        client = NetworkGatewayObserver(SimpleNamespace(
            config=SimpleNamespace(gateway_request_timeout=timeout),
            gateway_request_identity=lambda: {"user_id": owner, "channel": "feishu"},
            gateway_network_headers=lambda: {"X-Gateway-Token": self.token},
        ), f"http://127.0.0.1:{self.port}")
        code, result = client.request_json(method, path, payload)
        subtype = "no_http_response" if code == 0 else result.get("error_code")
        if subtype in ("no_http_response", "GATEWAY_HTTP_BUSY"):
            print(json.dumps({"stage": "fixture_transport_gap", "transport": subtype, "http_status": code,
                              "method": method, "path": path, "owner": owner,
                              "monotonic_ns": time.monotonic_ns()}), flush=True)
        return code, result

    def control_status(self, owner, operation, *, timeout=5):
        observer = NetworkGatewayObserver(SimpleNamespace(
            config=SimpleNamespace(gateway_request_timeout=timeout),
            gateway_request_identity=lambda: {"user_id": owner, "channel": "feishu"},
            gateway_network_headers=lambda: {"X-Gateway-Token": self.token, "X-Conversation-Id": owner},
        ), f"http://127.0.0.1:{self.port}")
        return observer.request_json("GET", f"/control-status/{operation}")

    def ask(self, owner, prompt, *, timeout=5):
        client_message_id = f"wire-{uuid4().hex}"
        request_id, _ = http_input_identity(user_id=owner, channel="feishu", conversation_id=owner,
                                            message_id=client_message_id)
        code, data = self.request(owner, "POST", "/ask", {
            "prompt": prompt, "conversation_id": owner, "delivery_intent": "queue",
            "metadata": {"message_id": client_message_id},
        }, timeout=timeout)
        if code == 202 and data.get("delivery_status") == "accepted":
            assert data["request_id"] == request_id, data
            return request_id
        assert code in (0, 202, 503), (request_id, code, data)

        def read_original_receipt():
            status, receipt = self.request(owner, "GET", f"/input-status/{request_id}")
            assert status in (0, 200, 202, 404, 503), (request_id, status, receipt)
            if status in (200, 202) and receipt.get("delivery_status") == "accepted":
                assert receipt["request_id"] == request_id, receipt
                return request_id
            return None

        return _until(read_original_receipt,
                      f"单次 POST 的原收件回执 {request_id}（HTTP {code}，client_message_id={client_message_id}）",
                      seconds=timeout, poll_interval=0.25)

    def wait_result(self, owner, request_id, *, seconds=_WAIT_SECONDS):
        deadline = time.monotonic() + seconds

        def read():
            code, payload = self.request(owner, "GET", f"/result/{request_id}",
                                         timeout=min(5, max(0.1, deadline - time.monotonic())))
            if code == 200:
                return payload
            # 仅重查实际运输间隙和明确 HTTP 宿主背压，原观察期限不因重查重置。
            busy = code == 503 and payload.get("error_code") == "GATEWAY_HTTP_BUSY"
            assert code in (0, 202, 404) or busy, (code, payload)
            return None

        return _until(read, f"{owner} 原请求终态", seconds=seconds, poll_interval=0.25)

    def wait_model_closeout(self, owner, request_id):
        deadline = time.monotonic() + _WAIT_SECONDS
        def read():
            code, payload = self.request(owner, "GET", f"/result/{request_id}",
                                         timeout=min(5, max(0.1, deadline - time.monotonic())))
            if code == 0 or (code == 503 and payload.get("error_code") == "GATEWAY_HTTP_BUSY"):
                return None
            assert code == 202, (code, payload)
            return payload if payload.get("model_wait_closeout", {}).get("physical_pending") else None

        return _until(read, f"{owner} 模型物理退出未确认", poll_interval=0.25)

    def processing(self, request_id):
        try:
            return kept_json(self.paths.processing / f"{request_id}.json")
        except FileNotFoundError:
            return {}


@contextmanager
def _provider(tmp_path, *, late_tool=False, tool_round=False):
    fake = _LoopbackProvider(tmp_path / "wire-provider-events.jsonl", late_tool=late_tool, tool_round=tool_round)
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{upstream.server_address[1]}/v1", fake
    finally:
        fake.release_endpoint("test_cleanup")
        fake.release_unwind.set()
        upstream.shutdown()
        upstream.server_close()
        worker.join(timeout=4)


def _agent(tmp_path, base, *, wall_deadline=False, short_deadline=False, setup_profiles=True,
           lease_timeout=60, in_slot_backoff_max_seconds=None):
    home = tmp_path / "home"
    extra = {}
    if wall_deadline:
        extra["provider_transient_turn_resume_max_count"] = 0
    if in_slot_backoff_max_seconds is not None:
        extra["provider_in_slot_backoff_max_seconds"] = in_slot_backoff_max_seconds
    config = AgentConfig(
        model_backend="echo", model_name="wire-bootstrap", my_agent_home=str(home),
        gateway_per_user_owner_scoping=True, gateway_global_inflight_limit=4,
        gateway_user_inflight_limit=4, gateway_http_max_request_workers=12,
        gateway_processing_timeout_seconds=lease_timeout, request_timeout=2 if short_deadline else 30, prompt_files=[],
        dynamic_timeout_min=2 if short_deadline else 30, dynamic_timeout_max=3 if short_deadline else 120,
        enable_plugins=False, enable_subagents=False, enable_self_learning=False,
        stream_enabled=not wall_deadline, **extra,
    )
    agent = SimpleAgent(config, tmp_path / "workspace")
    for user in (("wire-a", "wire-b") if setup_profiles else ()):
        owner = resolve_owner_home(agent.home_paths.root, OwnerIdentity.provider_user("feishu", user))
        host = SimpleNamespace(config=agent.config, home_paths=home_paths_with_owner(agent.home_paths, owner))
        key = str(uuid4())
        profile = {"model_backend": "openai_compatible", "model_name": f"wire-local-{user}",
                   "api_base": base, "api_key": "test-only-not-a-credential", "capability": "agentic"}
        assert execute_model_profile_operation(host, "add", {"profile_id": key, "profile": profile})["ok"]
        assert execute_model_profile_operation(host, "set_default", {"profile_id": key})["ok"]

    return agent


def _limit_physical_pool(monkeypatch):
    # 只缩小真物理池，保留生产 worker/Future、原派发和至少两个逻辑认领。
    pool_factory = gateway_loops.DurableDaemonThreadPoolExecutor

    def one_physical_worker(*args, **kwargs):
        if kwargs.get("thread_name_prefix") == "gw-exec":
            kwargs["max_workers"] = 1
        return pool_factory(*args, **kwargs)

    monkeypatch.setattr(gateway_loops, "DurableDaemonThreadPoolExecutor", one_physical_worker)


@contextmanager
def _serve_gateway(agent, tmp_path):
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    stop = threading.Event()
    context = gateway_loops.GatewayRunContext(agent, paths, tmp_path / "not-read-config.yaml")
    loop = threading.Thread(target=gateway_loops._gateway_request_loop, args=(context, paths, stop), daemon=True)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(agent.config),
    ))
    server.start()
    # 与 Gateway 进程启动一致，把 HTTP 停止车道交给后台停止义务调度器。
    router = getattr(server.server, "_lanes", None)
    context.stop_lane_binding.set_result(router if router and router._stop_executor else None)
    loop.start()
    token = GatewayClientCredentials(agent.home_paths.root).headers()["X-Gateway-Token"]
    try:
        yield _GatewayWire(server.server.server_address[1], token, paths)
    finally:
        original_error = sys.exception()
        stop.set()
        server.stop()
        loop.join(timeout=12)
        if loop.is_alive():
            explanation = "Gateway 派发线程未在隔离测试清退"
            if original_error is None:
                pytest.fail(explanation)
            original_error.add_note(explanation)


def _pause_native_unwind(monkeypatch, fake):
    original = OpenAICompatibleBackend.generate

    def hold_after_real_transport(self, prompt, *args, **kwargs):
        try:
            return original(self, prompt, *args, **kwargs)
        finally:
            options = kwargs.get("request_options")
            if (self.model_name == _OWNER_A_MODEL and not fake.allow_followup.is_set()
                    and not fake.preparing.is_set() and not getattr(options, "is_probe", False)):
                fake.unwind_entered.set()
                fake.release_unwind.wait(35)

    monkeypatch.setattr(OpenAICompatibleBackend, "generate", hold_after_real_transport)


def _prepare_real_owner_context(client, fake):
    # 真 Gateway 按原 owner/conversation 初始化并切实完成两个独立请求。
    # 冷阶段的请求和能力探针不计入下面的模型等待、物理端点或停止证据。
    for owner in ("wire-a", "wire-b"):
        request_id = client.ask(owner, _OWNER_READY_PROMPT, timeout=30)
        result = client.wait_result(owner, request_id, seconds=_OWNER_READY_SECONDS)
        assert result["status"] == "done" and _REPLY in result["response"], (owner, result)
        fake.owner_ready(owner, request_id)
    fake.fixture_ready()


@contextmanager
def _gateway(tmp_path, monkeypatch, *, late_tool=False, wall_deadline=False, short_deadline=False,
             pause_unwind=False, tool_round=False, in_slot_backoff_max_seconds=None):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    _limit_physical_pool(monkeypatch)
    with _provider(tmp_path, late_tool=late_tool, tool_round=tool_round) as (base, fake):
        if pause_unwind:
            _pause_native_unwind(monkeypatch, fake)
        agent = _agent(
            tmp_path, base, wall_deadline=wall_deadline, short_deadline=short_deadline,
            in_slot_backoff_max_seconds=in_slot_backoff_max_seconds,
        )
        with _serve_gateway(agent, tmp_path) as client:
            try:
                _prepare_real_owner_context(client, fake)
                yield client, fake
            finally:
                fake.release_endpoint("test_cleanup")
                fake.release_unwind.set()


def _fingerprint(row):
    assert row["status"] == "processing" and row["execution_attempt_id"] and row["lease_epoch"] is not None and row["lease_owner"], row
    return row["id"], row["execution_attempt_id"], row["lease_epoch"], row["lease_owner"]


def test_gateway_parked_model_returns_physical_slot_and_preserves_claim(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (client, fake):
        first = client.ask("wire-a", _HELD)
        assert fake.entered.wait(_START_SECONDS), "A 未到达真实回环模型端点"
        claimed = client.processing(first)
        key = _fingerprint(claimed)
        assert client.request("wire-a", "GET", f"/result/{first}")[0] == 202

        other = client.ask("wire-b", _FREE)
        assert fake.other_entered.wait(_WAIT_SECONDS), f"B 未在窗口内到达模型端点，当前认领 {client.processing(other)!r}"
        assert not fake.finished.is_set() and not fake.release.is_set()
        other_result = client.wait_result("wire-b", other)
        assert other_result["ok"] and _REPLY in other_result["response"], other_result
        b_terminal = fake.gateway_terminal("wire-local-wire-b", other)
        assert not fake.finished.is_set()
        heartbeat = claimed.get("lease_heartbeat_at", 0)
        renewed = _until(
            lambda: (row if (row := client.processing(first)).get("lease_heartbeat_at", 0) > heartbeat else None),
            "挂起状态下的真实续租",
        )
        assert _fingerprint(renewed) == key
        assert not fake.finished.is_set()

        fake.release_endpoint("independent_owner_terminal_and_original_lease_verified")
        result = client.wait_result("wire-a", first)
        assert result["ok"] and _LATE in result["response"], result
        assert fake.finished.wait(_WAIT_SECONDS)
        with fake.lock:
            assert [held for held, _ in fake.prompts] == [True, False]
            a_entered, b_entered = [x for x in fake.events if x["stage"] == "endpoint_entered"]
            released, = [x for x in fake.events if x["stage"] == "release"]
            a_exit, = [x for x in fake.events if x["stage"] == "endpoint_exit" and x["held"]]
            assert a_entered["held"] and not b_entered["held"]
            assert a_exit["reason"] == "response_sent", fake.events
            assert (a_entered["monotonic_ns"] < b_entered["monotonic_ns"]
                    <= b_terminal["monotonic_ns"] < released["monotonic_ns"] < a_exit["monotonic_ns"]), fake.events


def test_gateway_stop_while_model_endpoint_held_fences_late_tool(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch, late_tool=True, pause_unwind=True) as (client, fake):
        turn = client.ask("wire-a", _HELD)
        assert fake.entered.wait(_START_SECONDS)
        original = _fingerprint(client.processing(turn))
        assert original[0] == turn
        status, receipt = client.request("wire-a", "POST", "/control", {
            "command": "/stop", "conversation_id": "wire-a",
            "metadata": {"message_id": "wire-stop", "expected_turn_id": turn},
        })
        assert status in (200, 202), receipt
        pending_operation = None
        if receipt.get("ok") is False:
            assert status == 202 and receipt.get("control_state") == "stop_convergence_pending", receipt
            pending_operation = receipt.get("operation_id")
            assert isinstance(pending_operation, str) and pending_operation, receipt
        closeout = client.wait_model_closeout("wire-a", turn)
        if pending_operation:
            status, observed = client.control_status("wire-a", pending_operation)
            assert status == 200 and observed.get("operation_id") == pending_operation, observed
            assert observed.get("control_state") in {"stop_convergence_pending", "completed"}, observed
        assert closeout["status_phase"] == "closing", closeout
        assert closeout["model_wait_closeout"]["phase"] == "stop", closeout
        assert closeout["model_wait_closeout"]["error_code"] == "INTERRUPTED", closeout
        assert _fingerprint(client.processing(turn)) == original
        assert not fake.finished.is_set()
        other = client.ask("wire-b", _FREE)
        assert client.wait_result("wire-b", other)["ok"]
        fake.release_endpoint("stop_closeout_verified")
        assert fake.finished.wait(_WAIT_SECONDS)
        assert fake.unwind_entered.wait(_WAIT_SECONDS), "原生 transport 没有离开原调用"
        assert client.request("wire-a", "GET", f"/result/{turn}")[0] == 202
        fake.release_unwind.set()
        result = client.wait_result("wire-a", turn)
        assert result["status"] == "interrupted" and result["error_code"] == "INTERRUPTED", result
        fake.allow_followup.set()
        assert client.wait_result("wire-a", client.ask("wire-a", _FREE))["ok"]
        late_result = client.wait_result("wire-a", turn)
        assert late_result["status"] == "interrupted" and late_result["error_code"] == "INTERRUPTED", late_result
        assert _LATE not in str(late_result), late_result
        assert not list(tmp_path.rglob(_EFFECT)), "停止后迟到的工具实际写入了文件"
        with fake.lock:
            assert sum(held for held, _ in fake.prompts) == 1


def test_gateway_resumes_original_tool_round_once(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch, tool_round=True) as (client, fake):
        turn = client.ask("wire-a", _TOOL)
        assert fake.entered.wait(_START_SECONDS), "provider 未收到原 write_file 的工具结果"
        original = _fingerprint(client.processing(turn))
        effects = list(tmp_path.rglob(_EFFECT))
        assert len(effects) == 1 and effects[0].read_bytes() == b"once\n", effects
        sibling = client.ask("wire-b", _FREE)
        assert client.wait_result("wire-b", sibling)["ok"]
        assert _fingerprint(client.processing(turn)) == original
        fake.release_endpoint("original_tool_round_verified")
        result = client.wait_result("wire-a", turn)
        assert result["ok"] and _LATE in result["response"], result
        assert effects[0].read_bytes() == b"once\n"
        with fake.lock:
            calls = [payload for _, payload in fake.prompts if payload["model"] == _OWNER_A_MODEL]
        assert len(calls) == 2
        messages = calls[1]["messages"]
        assert sum(message.get("role") == "tool" and message.get("tool_call_id") == "call_wire_write_file"
                   for message in messages) == 1, messages


def test_gateway_model_timeout_returns_before_late_endpoint_finishes(tmp_path, monkeypatch):
    # 非流式 OpenAI HTTP 由模型宿主管墙钟。暂停真实 transport 返回后的清退，
    # 以观察超时公布、真实退出和规范终态的先后关系。
    with _gateway(tmp_path, monkeypatch, late_tool=True, wall_deadline=True,
                  short_deadline=True, pause_unwind=True) as (client, fake):
        turn = client.ask("wire-a", _HELD)
        assert fake.entered.wait(_START_SECONDS)
        original = _fingerprint(client.processing(turn))
        closeout = client.wait_model_closeout("wire-a", turn)
        assert closeout["status_phase"] == "closing", closeout
        marker = closeout["model_wait_closeout"]
        assert marker["phase"] == "timeout" and marker["error_code"] == "PROVIDER_TIMEOUT", marker
        assert _fingerprint(client.processing(turn)) == original
        assert not fake.finished.is_set() and not fake.release.is_set()
        assert client.wait_result("wire-b", client.ask("wire-b", _FREE))["ok"]
        fake.release_endpoint("provider_wall_deadline_verified")
        assert fake.finished.wait(_WAIT_SECONDS)
        assert fake.unwind_entered.wait(_WAIT_SECONDS)
        assert client.request("wire-a", "GET", f"/result/{turn}")[0] == 202
        fake.release_unwind.set()
        result = client.wait_result("wire-a", turn)
        assert result["status"] == "failed" and result["error_code"] == "PROVIDER_TIMEOUT", result
        assert result["interruption_reason"] == "provider_wall_deadline", result
        assert _LATE not in str(result)
        assert not list(tmp_path.rglob(_EFFECT))
        with fake.lock:
            assert sum(held for held, _ in fake.prompts) == 1


def test_gateway_default_provider_transient_retry_preserves_one_tool_effect(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch, tool_round=True, short_deadline=True,
                  in_slot_backoff_max_seconds=30.0) as (client, fake):
        turn = client.ask("wire-a", _TOOL)
        assert fake.entered.wait(_START_SECONDS), "真实端点没有收到原工具结果"
        original = _fingerprint(client.processing(turn))
        effects = list(tmp_path.rglob(_EFFECT))
        assert len(effects) == 1 and effects[0].read_bytes() == b"once\n", effects

        def read_requeue():
            path = client.paths.inbox / f"{turn}.json"
            try:
                row = kept_json(path)
            except FileNotFoundError:
                return None
            return row if row.get("active_turn_recovery", {}).get("cause") == "provider_transient_resume" else None

        pending = _until(read_requeue, "默认 provider 瞬态重排", seconds=_START_SECONDS)
        recovery = pending["active_turn_recovery"]
        assert pending["id"] == turn and pending["attempts"] == 1, pending
        assert (recovery["dead_execution_attempt_id"], pending["lease_epoch"]) == original[1:3], pending
        assert recovery["provider_resume_count"] == 1, recovery
        assert (recovery["provider_first_failed_at"] < recovery["requeued_at"]
                < recovery["first_eligible_at"] < recovery["provider_retry_deadline_at"]), recovery
        code, stop = client.request("wire-a", "POST", "/control", {
            "command": "/stop", "conversation_id": "wire-a",
            "metadata": {"message_id": "wire-stop-requeued", "expected_turn_id": turn},
        })
        assert code in (200, 202), stop
        pending_operation = None
        # An accepted stop may still be converging (HTTP 202, control_state=stop_convergence_pending), with ok
        #   either False or True; any pending handoff must converge to completed.
        if stop.get("ok") is False or stop.get("control_state") == "stop_convergence_pending":
            assert code == 202 and stop.get("control_state") == "stop_convergence_pending", stop
            pending_operation = stop.get("operation_id")
            assert isinstance(pending_operation, str) and pending_operation, stop
        result = client.wait_result("wire-a", turn)
        assert result["status"] in {"cancelled", "interrupted"}, result
        if pending_operation:
            def stop_converged():
                status, observed = client.control_status("wire-a", pending_operation)
                assert status == 200 and observed.get("operation_id") == pending_operation, observed
                assert observed.get("control_state") in {"stop_convergence_pending", "completed"}, observed
                return observed if observed.get("control_state") == "completed" else None

            _until(stop_converged, f"后台停止回执收敛 {pending_operation}")
        fake.release_endpoint("transient_requeue_cancelled")
        assert fake.finished.wait(_WAIT_SECONDS)
        fake.allow_followup.set()
        assert client.wait_result("wire-a", client.ask("wire-a", _FREE))["ok"]
        assert client.wait_result("wire-a", turn)["status"] == result["status"]
        assert effects[0].read_bytes() == b"once\n"
        with fake.lock:
            sent = [payload for held, payload in fake.prompts if held]
        assert 1 <= len(sent) <= 2, sent
        assert all(sum(message.get("tool_call_id") == "call_wire_write_file" for message in payload["messages"]) == 1
                   for payload in sent), sent


def _gateway_process(tmp_path, base, ready, shutdown, landed, setup):
    from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool

    os.environ["HOME"] = os.environ["MY_AGENT_HOME"] = str(tmp_path / "home")
    agent = _agent(tmp_path, base, setup_profiles=setup, lease_timeout=5)
    with pytest.MonkeyPatch.context() as patch:
        _limit_physical_pool(patch)
        if setup:
            execute = WriteFileTool.execute

            def after_real_effect(self, params):
                outcome = execute(self, params)
                if Path(str(params.get("path") or "")).name == _EFFECT and (effects := list(tmp_path.rglob(_EFFECT))):
                    # 真 append 已落盘，原工具结果尚未返回给轮次或 provider。
                    if effects[0].read_bytes() == b"once\n":
                        landed.set()
                        shutdown.poll(None)
                return outcome

            patch.setattr(WriteFileTool, "execute", after_real_effect)
        with _serve_gateway(agent, tmp_path) as client:
            ready.send((client.port, client.token, client.paths))
            shutdown.poll(None)


@contextmanager
def _spawn_gateway(tmp_path, base, *, setup):
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    shutdown_reader, shutdown_writer = ctx.Pipe(duplex=False)
    landed = ctx.Event()
    process = ctx.Process(target=_gateway_process, args=(tmp_path, base, writer, shutdown_reader, landed, setup))
    process.start()
    writer.close()
    shutdown_reader.close()
    try:
        assert reader.poll(_PROCESS_READY_SECONDS), f"冷启动阶段的 Gateway 子进程未发表监听信息，exit={process.exitcode}"
        yield _GatewayWire(*reader.recv()), process, landed
    finally:
        reader.close()
        # EOF 唤醒监听者。强杀等在多进程 Event 上的子进程后，Event.set 可能一直等已死进程确认。
        shutdown_writer.close()
        process.join(timeout=8)
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        assert not process.is_alive()


def test_gateway_restart_does_not_replay_unconfirmed_write(tmp_path):
    with _provider(tmp_path, tool_round=True) as (base, fake):
        with _spawn_gateway(tmp_path, base, setup=True) as (client, original, landed):
            with fake.lock:
                fake._record("original_gateway_listener_ready", pid=original.pid)
            _prepare_real_owner_context(client, fake)
            turn = client.ask("wire-a", _TOOL)
            assert landed.wait(_WAIT_SECONDS), "原真实文件副作用尚未到达结果未返回检查点"
            effects = list(tmp_path.rglob(_EFFECT))
            assert len(effects) == 1 and effects[0].read_bytes() == b"once\n"
            with fake.lock:
                fake._record("tool_written_result_unconfirmed", request_id=turn, pid=original.pid)
            original.kill()
            original.join(timeout=6)
            assert original.exitcode is not None and original.exitcode < 0
            with fake.lock:
                fake._record("original_gateway_exit", pid=original.pid, exit_code=original.exitcode)

        # 若恢复能安全地沿持久证明继续完成复核，允许扣合原回合，但绝不重复 append。
        fake.release_endpoint("original_gateway_killed")
        with _spawn_gateway(tmp_path, base, setup=False) as (restarted, successor, _):
            with fake.lock:
                fake._record("replacement_gateway_listener_ready", pid=successor.pid)
            sibling = restarted.ask("wire-b", _FREE, timeout=30)
            assert restarted.wait_result("wire-b", sibling, seconds=_OWNER_READY_SECONDS)["ok"]
            outcome = restarted.wait_result("wire-a", turn)
            assert outcome["status"] in {"done", "failed", "cancelled"}, outcome
            assert effects[0].read_bytes() == b"once\n"
            with fake.lock:
                reissued_tool = [
                    payload for _, payload in fake.prompts
                    if payload["model"] == _OWNER_A_MODEL
                    and not any(message.get("role") == "tool" for message in payload["messages"])
                ]
            assert len(reissued_tool) == 1, "恢复重新要求 provider 决定未确认的工具副作用"
