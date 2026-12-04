"""批次三热路径回归，使用真实文件及可控制的并发时序。"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery, ingress
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.contracts.tool_approval import ToolApprovalDecision, ToolApprovalRequest
from agent_py_agent.agent.gateway_parts import permission_bridge, progress_reader, stream_writer
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.stream_approval import (
    StreamApproval,
    StreamApprovalRequestOptions,
)
from agent_py_agent.agent.llm_scale import redis_admission
from agent_py_agent.agent.llm_scale.concurrency import ConcurrencyTimeout
from agent_py_agent.agent.plugin_host import streams
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.queue_worker import DeliveryContext, LostDeliveryLease


@pytest.mark.parametrize("kind", ["ingress", "reply"])
def test_spool_record_sync_does_not_block_other_records(tmp_path, monkeypatch, kind):
    if kind == "ingress":
        store = ingress.GatewayIngressStore(tmp_path)

        def sample(name):
            return ingress.build_gateway_ingress_record(
                channel="test", user_id=name, conversation_id=name, provider_message_id=name,
                content=name, metadata={}, timestamp=1,
            )

        original = ingress._write_private_json
        module, writer = ingress, "_write_private_json"
        slow_path = store._record_path(sample("slow").ingress_id)
    else:
        store = delivery.GatewayReplyDeliveryStore(tmp_path)

        def sample(name):
            return delivery.PendingGatewayReply(name, "test", name, "message")

        original = delivery._atomic_write_json
        module, writer = delivery, "_atomic_write_json"
        slow_path = store._pending_path("slow")

    entered, release = threading.Event(), threading.Event()

    def blocked(path, row):
        if path == slow_path:
            entered.set()
            assert release.wait(5)
        original(path, row)

    monkeypatch.setattr(module, writer, blocked)
    slow, fast = sample("slow"), sample("fast")
    with ThreadPoolExecutor(max_workers=3) as workers:
        try:
            first = workers.submit(store.put_if_absent, slow)
            assert entered.wait(2)
            other = workers.submit(store.put_if_absent, fast)
            replay = workers.submit(store.put_if_absent, slow)
            assert other.result(timeout=2)[:2] == (fast, True)
            assert not replay.done()
        finally:
            release.set()
        assert first.result(timeout=2)[:2] == (slow, True)
        assert replay.result(timeout=2)[:2] == (slow, False)
    assert {entry.user_id for entry in store.pending()} == {"fast", "slow"}
    store.close()


def test_ingress_discovers_untracked_restored_record_promptly(tmp_path):
    store = ingress.GatewayIngressStore(tmp_path)

    def sample(name):
        return ingress.build_gateway_ingress_record(channel="test", user_id=name, conversation_id=name,
            provider_message_id=name, content=name, metadata={}, timestamp=1)

    first, restored = sample("first"), sample("restored")
    store.put_if_absent(first)
    store.maintenance()
    path = store._record_path(restored.ingress_id)
    ingress._write_private_json(path, restored.to_dict())
    store.maintenance()
    assert {row.ingress_id for row in store.pending()} == {first.ingress_id, restored.ingress_id}
    store.close()


def _new_progress(tmp_path):
    paths = gateway_paths_from_root(tmp_path)
    chunk = gateway_chunk_path(paths, "stream")
    stream_writer.open_chunk_stream(chunk)
    return paths, chunk, {"request_id": "stream", "terminal": None}


class _MeasuredProgress:
    def __init__(self, handle, reads):
        self._handle = handle
        self._reads = reads

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def read(self, count):
        content = self._handle.read(count)
        self._reads.append(len(content))
        return content


def test_progress_subscriber_reads_new_bytes_once_even_through_idle(tmp_path, monkeypatch):
    paths, chunk, facts = _new_progress(tmp_path)
    original = progress_reader.open_request_progress
    reads = []

    @contextmanager
    def measured(*args, **kwargs):
        with original(*args, **kwargs) as handle:
            yield _MeasuredProgress(handle, reads)

    monkeypatch.setattr(progress_reader, "open_request_progress", measured)
    reader = streams.RequestProgressReader(paths, "stream")

    def append(count):
        for index in range(count):
            stream_writer.write_chunk_event(chunk, {"kind": "assistant_commentary", "text": f"frame-{index:04d} " + "a" * 5500})

    append(200)
    position = {}
    for _ in range(200):
        event, position, _ = streams.request_progress(paths, facts, position, reader=reader)
        assert event[0] == "assistant_delta"
    initial = chunk.stat().st_size
    assert initial > 1024 * 1024
    assert sum(reads) == initial
    for _ in range(20):
        event, position, pending = streams.request_progress(paths, facts, position, reader=reader)
        assert event is None and pending is False
    assert sum(reads) == initial

    for index in range(20):
        stream_writer.write_chunk_event(chunk, {"kind": "assistant_commentary", "text": f"append-{index}"})
        event, position, _ = streams.request_progress(paths, facts, position, reader=reader)
        assert event[1]["text"] == f"append-{index}"
    assert sum(reads) == chunk.stat().st_size
    cold = streams.RequestProgressReader(paths, "stream")
    before = sum(reads)
    event, position, pending = streams.request_progress(paths, facts, position, reader=cold)
    assert event is None and not pending
    assert sum(reads) - before == chunk.stat().st_size


def test_progress_cross_process_canonical_appends_read_each_frame_once(tmp_path, monkeypatch):
    paths, chunk, facts = _new_progress(tmp_path)
    original = progress_reader.open_request_progress
    reads = []

    @contextmanager
    def measured(*args, **kwargs):
        with original(*args, **kwargs) as handle:
            yield _MeasuredProgress(handle, reads)

    monkeypatch.setattr(progress_reader, "open_request_progress", measured)
    child = """from pathlib import Path
import sys
from agent_py_agent.agent.gateway_parts.stream_writer import write_chunk_event
for number in sys.stdin:
    write_chunk_event(Path(sys.argv[1]), {"kind": "assistant_commentary", "text": number.strip() + "x" * 4096})
    print("committed", flush=True)
"""
    flags = [] if getattr(sys, "_is_gil_enabled", lambda: True)() else ["-X", "gil=0"]
    args = [sys.executable, "-B", "-S", "-P", *flags, "-c", child, str(chunk)]
    child_env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    reader = streams.RequestProgressReader(paths, "stream")
    position = {}
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=child_env) as writer:
        try:
            for number in range(256):
                print(number, file=writer.stdin, flush=True)
                assert writer.stdout.readline().strip() == "committed"
                event, position, _ = streams.request_progress(paths, facts, position, reader=reader)
                assert event[1]["text"] == str(number) + "x" * 4096
                if number in (63, 127, 255):
                    assert sum(reads) == chunk.stat().st_size
            # 中段改写后接一次规范追加，不能用新代凭据为旧前缀背书。
            with chunk.open("r+b") as handle:
                handle.seek(2048)
                handle.write(b"y")
            print(256, file=writer.stdin, flush=True)
            assert writer.stdout.readline().strip() == "committed"
            with pytest.raises(HostAPIError) as error:
                streams.request_progress(paths, facts, position, reader=reader)
            assert error.value.code == "CURSOR_EXPIRED"
        finally:
            writer.stdin.close()
            try:
                writer.wait(timeout=10)
            except subprocess.TimeoutExpired:
                writer.kill()
                writer.wait()
        assert writer.returncode == 0


@pytest.mark.parametrize("mutation", ["replace", "truncate", "prefix_edit", "edit_then_append"])
def test_progress_rejects_changed_generation_before_cached_frame(tmp_path, mutation):
    paths, chunk, facts = _new_progress(tmp_path)
    reader = streams.RequestProgressReader(paths, "stream")
    for text in ("earlier", "cached"):
        stream_writer.write_chunk_event(chunk, {"kind": "assistant_commentary", "text": text})
    _, position, _ = streams.request_progress(paths, facts, {}, reader=reader)
    initial = chunk.read_bytes()
    if mutation == "replace":
        swap = chunk.with_suffix(".new")
        swap.write_bytes(initial)
        os.replace(swap, chunk)
    elif mutation == "truncate":
        with chunk.open("r+b") as handle:
            handle.truncate(position["offset"])
    else:
        with chunk.open("r+b") as handle:
            handle.seek(initial.index(b"earlier"))
            handle.write(b"HISTORY")
        if mutation == "edit_then_append":
            stream_writer.write_chunk_event(chunk, {"kind": "assistant_commentary", "text": "legitimate append"})
    with pytest.raises(HostAPIError) as caught:
        streams.request_progress(paths, facts, position, reader=reader)
    assert caught.value.code == "CURSOR_EXPIRED"


def _approval_request(*, lifetime=60):
    now = time.time()
    return ToolApprovalRequest.from_mapping({
        "permission_id": "permission",
        "request_id": "request",
        "tool_name": "tool",
        "title": "operation",
        "description": "fixture",
        "requested_at": now,
        "expires_at": now + lifetime,
        "binding": {
            "tool_name": "tool", "args_hash": "a" * 64, "run_id": "run",
            "operation_id": "operation", "idempotency_key": "idempotency",
        },
        "options": [
            {"id": "approve", "decision": "approved", "label": "批准"},
            {"id": "deny", "decision": "denied", "label": "拒绝"},
        ],
    })


@pytest.mark.parametrize("signal", ["decision", "cancel", "consumer_exit"])
def test_gateway_approval_uses_notifications_before_recheck(tmp_path, monkeypatch, signal):
    entered = threading.Event()
    original = permission_bridge.approval_wait_wake

    @contextmanager
    def observe(*args, **kwargs):
        with original(*args, **kwargs) as wake:
            def wait(timeout):
                entered.set()
                return wake.wait(timeout)

            yield SimpleNamespace(clear=wake.clear, wait=wait)

    request = _approval_request()
    monkeypatch.setattr(permission_bridge, "approval_wait_wake", observe)
    monkeypatch.setattr(permission_bridge, "approval_recheck_delay", lambda _delay: 60.0)
    token = CancellationToken()
    chunk = tmp_path / "request.chunks.jsonl"
    stream = StreamApproval(chunk, lambda _event: None, lambda: None)
    with ThreadPoolExecutor(max_workers=1) as worker:
        waiting = worker.submit(stream.request, request.to_dict(),
            options=StreamApprovalRequestOptions(interactive=True, cancellation_token=token))
        try:
            assert entered.wait(2)
            if signal == "decision":
                permission_bridge.write_gateway_permission_decision(
                    chunk, request, ToolApprovalDecision(request.permission_id, "approved"))
            elif signal == "consumer_exit":
                stream.close()
            else:
                token.cancel()
            expected = {"decision": "approved", "cancel": "cancelled", "consumer_exit": "unavailable"}
            assert waiting.result(timeout=2)["decision"] == expected[signal]
        finally:
            token.cancel()


def test_gateway_approval_obeys_absolute_deadline_without_polling(tmp_path, monkeypatch):
    monkeypatch.setattr(permission_bridge, "approval_recheck_delay", lambda _delay: 60.0)
    request = _approval_request(lifetime=0.05)
    decision = permission_bridge.wait_for_gateway_permission_decision(tmp_path / "request.chunks.jsonl", request)
    assert (decision.decision, decision.reason_code) == ("denied", "APPROVAL_TIMEOUT")


@pytest.mark.parametrize("phase", ["first_check", "waiting"])
@pytest.mark.parametrize("signal", ["cancel", "consumer_exit"])
def test_late_autonomous_approval_cannot_cross_stream_interruption(tmp_path, phase, signal):
    request = _approval_request()
    token = CancellationToken()
    provider_entered, provider_return = threading.Event(), threading.Event()
    calls = 0

    def provider(_request):
        nonlocal calls
        calls += 1
        if phase == "waiting" and calls == 1:
            return None
        provider_entered.set()
        assert provider_return.wait(5)
        return ToolApprovalDecision(request.permission_id, "approved")

    stream = StreamApproval(tmp_path / "request.chunks.jsonl", lambda _event: None, lambda: None)
    with ThreadPoolExecutor(max_workers=1) as worker:
        waiting = worker.submit(stream.request, request.to_dict(),
            options=StreamApprovalRequestOptions(True, provider, token))
        try:
            assert provider_entered.wait(2)
            if signal == "cancel":
                token.cancel()
            else:
                stream.close()
        finally:
            provider_return.set()
        result = waiting.result(timeout=2)
    assert result["decision"] == ("cancelled" if signal == "cancel" else "unavailable")


class _FullRedis:
    """一个许可和一条 Redis 阻塞队列，两者在脚本内按同一把锁修改。"""

    def __init__(self):
        self.held = False
        self.expiry_ms = 120000
        self.notify = True
        self.acquires = 0
        self.started_waiting = threading.Event()
        self.released = queue.Queue()
        self.lock = threading.Lock()

    def eval(self, script, _numkeys, *_args):
        with self.lock:
            if script == redis_admission._ACQUIRE_SCRIPT:
                self.acquires += 1
                if self.held:
                    return [0, self.expiry_ms]
                self.held = True
                return [1, 0]
            assert script == redis_admission._RELEASE_SCRIPT
            self.held = False
            if self.notify:
                self.released.put_nowait("available")
            return 1

    def blpop(self, key, timeout):
        self.started_waiting.set()
        try:
            return key, self.released.get(timeout=timeout)
        except queue.Empty:
            return None


def test_redis_slot_release_wakes_other_limiter_without_busy_retry():
    client = _FullRedis()
    holder = redis_admission.RedisConcurrencyLimiter(client, 1)
    contender = redis_admission.RedisConcurrencyLimiter(client, 1)

    def occupy():
        with contender.slot(timeout=3) as lease:
            lease.require_active()

    with ThreadPoolExecutor(max_workers=1) as workers:
        with holder.slot(timeout=0):
            waiting = workers.submit(occupy)
            assert client.started_waiting.wait(2)
            assert client.acquires == 2 and not waiting.done()
        waiting.result(timeout=2)
    assert client.acquires == 3


@pytest.mark.parametrize("signal", ["revoke", "deadline"])
def test_full_redis_slot_observes_delivery_lease_and_deadline(signal):
    client = _FullRedis()
    client.held = True
    limiter = redis_admission.RedisConcurrencyLimiter(client, 1)
    delivery = DeliveryContext(SimpleNamespace(claim_token="epoch", id=1, attempts=1), time.monotonic() + 120)

    def occupy():
        with limiter.slot(timeout=0.2 if signal == "deadline" else 15, delivery=delivery):
            pytest.fail("满槽时不能启动交付")

    with ThreadPoolExecutor(max_workers=1) as workers:
        waiting = workers.submit(occupy)
        assert client.started_waiting.wait(2)
        if signal == "revoke":
            delivery._revoke()
        expected = LostDeliveryLease if signal == "revoke" else ConcurrencyTimeout
        with pytest.raises(expected):
            waiting.result(timeout=2)
    assert client.acquires == 1
    assert not delivery._revocation_waiters


def test_redis_slot_rechecks_after_lost_release_hint(monkeypatch):
    client = _FullRedis()
    client.notify = False
    client.expiry_ms = 200
    monkeypatch.setattr(redis_admission.random, "uniform", lambda start, _end: start)
    limiter = redis_admission.RedisConcurrencyLimiter(client, 1)

    def occupy():
        with limiter.slot(timeout=3) as lease:
            lease.require_active()

    with ThreadPoolExecutor(max_workers=1) as workers:
        with limiter.slot(timeout=0):
            waiting = workers.submit(occupy)
            assert client.started_waiting.wait(2)
        assert not waiting.done()
        waiting.result(timeout=2)
    assert client.acquires == 3


def test_redis_releases_a_grant_received_after_deadline(monkeypatch):
    client = _FullRedis()
    stamp = [100.0]
    monkeypatch.setattr(redis_admission, "time", SimpleNamespace(monotonic=lambda: stamp[0]))
    original = client.eval

    def delayed(script, *args):
        reply = original(script, *args)
        if script == redis_admission._ACQUIRE_SCRIPT:
            stamp[0] += 2
        return reply

    monkeypatch.setattr(client, "eval", delayed)
    limiter = redis_admission.RedisConcurrencyLimiter(client, 1)
    with pytest.raises(ConcurrencyTimeout), limiter.slot(timeout=1):
        pytest.fail("过期后不能启动交付")
    assert not client.held
