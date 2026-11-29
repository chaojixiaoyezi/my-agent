"""遥测对账使用真实文件、原领域锁和隔离子进程。"""
from __future__ import annotations

import gc
import http.client
import json
import os
import select
import subprocess
import sys
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from threading import Event

import pytest

from agent_py_agent.agent.contracts import model_call_ledger
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFailureParams,
    ModelCallFirstTokenParams,
    ModelCallLedger,
    ModelCallLedgerContext,
    ModelCallLedgerOptions,
    ModelCallStartedParams,
    model_call_inflight_snapshot,
)
from agent_py_agent.agent.observability import telemetry_ledger as telemetry
from agent_py_agent.agent.observability.message_stage_timeline import message_stage_timeline
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector, TaskCallRecord

_WRITER = """
import os
import sys

from agent_py_agent.agent.observability import telemetry_ledger

home, action, prefix = sys.argv[1:]
ledger = telemetry_ledger.ToolTelemetryLedger(home)
telemetry_ledger.TELEMETRY_VOLUME_MAX_BYTES = 1800
if action == "witness":
    print("ready", flush=True)
assert sys.stdin.readline() == "start" + chr(10)

if action == "torn":
    original = os.write
    def interrupted(fd, data):
        if b'"call_id": "unacknowledged"' in bytes(data):
            original(fd, memoryview(data)[:19])
            os.fsync(fd)
            os._exit(82)
        return original(fd, data)
    os.write = interrupted
elif action == "rename":
    original = os.rename
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        if args[0] == "tool_calls.jsonl":
            os._exit(83)
    os.rename = interrupted
    os.supports_dir_fd.add(interrupted)
    telemetry_ledger.TELEMETRY_VOLUME_MAX_BYTES = 1
elif action in {"short", "witness"}:
    original = os.write
    def short(fd, data):
        return original(fd, memoryview(data)[:11])
    os.write = short

for i in range(12 if action == "normal" else 1):
    call_id = f"{prefix}-{i}" if action == "normal" else prefix
    record = ledger.record_tool_call(telemetry_ledger.ToolCallRecord(call_id, "tool"))
    print(record.call_id, flush=True)
"""


def _child(stack, home, action, prefix):
    options = ["-X", "gil=0"] if sys.version_info >= (3, 14) and not sys._is_gil_enabled() else []
    process = subprocess.Popen(
        [sys.executable, *options, "-c", _WRITER, str(home), action, prefix],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )

    def reap():
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    stack.callback(reap)
    return process


def _read_ids(directory):
    rows = []
    for volume in sorted(directory.glob("tool_calls*.jsonl")):
        raw = volume.read_bytes()
        assert not raw or raw.endswith(b"\n")
        rows.extend(json.loads(line)["call_id"] for line in raw.splitlines())
    return rows


@pytest.mark.skipif(os.rename not in os.supports_dir_fd, reason="需要 POSIX 锚定轮转")
def test_concurrent_durable_append_rotation_and_crash_recovery(tmp_path):
    directory = tmp_path.joinpath(*telemetry.PARTS)
    ledger = telemetry.ToolTelemetryLedger(tmp_path)
    ledger.record_tool_call(telemetry.ToolCallRecord("seed", "tool"))
    fd = os.open(directory / "tool_calls.jsonl", os.O_RDONLY)
    with ExitStack() as stack:
        stack.callback(os.close, fd)
        writers = [_child(stack, tmp_path, "normal", f"writer-{i}") for i in range(4)]
        for process in writers:
            process.stdin.write("start\n")
            process.stdin.flush()
        acknowledged = {"seed"}
        for process in writers:
            stdout, stderr = process.communicate(timeout=25)
            assert process.returncode == 0, stderr
            assert len(stdout.splitlines()) == 12
            acknowledged.update(stdout.splitlines())
        assert len(acknowledged) == 49
        assert len(tuple(directory.glob("tool_calls.*.jsonl"))) >= 3
        assert os.fstat(fd).st_ino != (directory / "tool_calls.jsonl").stat().st_ino

        for action, prefix, code in (("torn", "unacknowledged", 82), ("short", "short", 0),
                                     ("rename", "sealed-before-exit", 83), ("short", "after-restart", 0)):
            process = _child(stack, tmp_path, action, prefix)
            stdout, stderr = process.communicate("start\n", timeout=25)
            assert process.returncode == code, stderr
            assert stdout.splitlines() == ([prefix] if code == 0 else [])
        stored = _read_ids(directory)
        expected = acknowledged | {"short", "sealed-before-exit", "after-restart"}
        assert set(stored) == expected and len(stored) == len(expected)
        sidecars = list(directory.glob(".tool_calls.jsonl.torn-*"))
        assert len(sidecars) == 1 and sidecars[0].stat().st_size == 19
        original_rows = [json.loads(line)["call_id"] for line in os.read(fd, os.fstat(fd).st_size).splitlines()]
        assert original_rows[0] == "seed" and set(original_rows) <= acknowledged


@pytest.mark.skipif(not hasattr(os, "pread"), reason="需要原 POSIX 尾部校验")
def test_zero_write_while_repairing_complete_tail_blocks_next_append(tmp_path, monkeypatch):
    ledger = telemetry.ToolTelemetryLedger(tmp_path)
    ledger.record_tool_call(telemetry.ToolCallRecord("seed", "tool"))
    active = tmp_path.joinpath(*telemetry.PARTS, "tool_calls.jsonl")
    raw = active.read_bytes()
    active.write_bytes(raw[:-1])
    original = os.write

    def zero_newline(fd, data):
        return 0 if bytes(data) == b"\n" else original(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", zero_newline)
        with pytest.raises(OSError, match="tail newline write was short; append not started"):
            ledger.record_tool_call(telemetry.ToolCallRecord("next", "tool"))
    assert active.read_bytes() == raw[:-1]
    ledger.record_tool_call(telemetry.ToolCallRecord("next", "tool"))
    assert _read_ids(active.parent) == ["seed", "next"]


@pytest.mark.skipif(os.name == "nt", reason="需要对进程管道使用 POSIX select")
def test_projection_witness_io_does_not_hold_writer_lock(tmp_path, monkeypatch):
    original = telemetry.note_owner_append
    entered, release = Event(), Event()

    def wait_in_first_witness(home, parts, before, after, *, raw_after):
        if not entered.is_set():
            entered.set()
            assert release.wait(45)
        return original(home, parts, before, after, raw_after=raw_after)

    ledger = telemetry.ToolTelemetryLedger(tmp_path)
    ledger.record_tool_call(telemetry.ToolCallRecord("seed", "tool"))
    monkeypatch.setattr(telemetry, "note_owner_append", wait_in_first_witness)
    with ThreadPoolExecutor(max_workers=1) as executor, ExitStack() as stack:
        writer = _child(stack, tmp_path, "witness", "other-process")
        assert select.select([writer.stdout], [], [], 40)[0]
        assert writer.stdout.readline() == "ready\n"
        slow = executor.submit(ledger.record_tool_call, telemetry.ToolCallRecord("slow-index", "tool"))
        try:
            assert entered.wait(10)
            stdout, stderr = writer.communicate("start\n", timeout=20)
            assert writer.returncode == 0, stderr
            assert stdout.splitlines() == ["other-process"]
        finally:
            release.set()
        slow.result(timeout=10)
    assert _read_ids(tmp_path.joinpath(*telemetry.PARTS)) == ["seed", "slow-index", "other-process"]


def _start(ledger, call_id):
    ledger.started(ModelCallStartedParams(call_id, "test", "private-model", 1))


def test_process_model_stats_track_only_active_ledgers_and_stale_trim():
    now = [100.0]
    clock_reads = []

    def clock():
        clock_reads.append(now[0])
        return now[0]

    idle = [ModelCallLedger(context=ModelCallLedgerContext(clock)) for _ in range(70)]
    for number, ledger in enumerate(idle):
        _start(ledger, str(number))
        ledger.failed(ModelCallFailureParams(str(number), "test"))

    ledger = ModelCallLedger(ModelCallLedgerOptions(max_records=1, open_call_stale_seconds=10),
                             ModelCallLedgerContext(clock))
    _start(ledger, "old")
    now[0] = 102.0
    _start(ledger, "new")
    ledger.first_token(ModelCallFirstTokenParams("new"))
    clock_reads.clear()
    assert model_call_inflight_snapshot() == (2, 2.0)
    assert clock_reads == [102.0]

    now[0] = 111.0
    _start(ledger, "trim-trigger")
    assert model_call_inflight_snapshot() == (2, 9.0)
    ledger.failed(ModelCallFailureParams("new", "test"))
    assert model_call_inflight_snapshot() == (1, 0.0)
    reference = weakref.ref(ledger)
    del ledger
    gc.collect()
    assert reference() is None
    assert model_call_inflight_snapshot() == (0, 0.0)


def test_public_status_sends_only_numeric_model_inflight_facts(tmp_path):
    from agent_py_agent.agent.gateway_parts import http_service
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.tests.test_takeover_p1_sealed_progress import _running_http

    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    now = [100.0]
    ledger = ModelCallLedger(context=ModelCallLedgerContext(lambda: now[0]))
    fields = ("in_flight_model_call_count", "oldest_in_flight_model_call_age_seconds")

    def read_status(port):
        publisher = http_service._server_instance.status_publisher
        target = publisher.current.version + 2
        deadline = time.monotonic() + 10.0
        while publisher.current.version < target:
            publisher.request_refresh()
            remaining = deadline - time.monotonic()
            assert remaining > 0, (
                f"status_publisher 未在 10s 内发布到版本 {target}（当前 {publisher.current.version}）"
            )
            time.sleep(min(0.01, remaining))
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as client:
            client.request("GET", "/status")
            with client.getresponse() as response:
                assert response.status == 200
                payload = response.read()
        assert b"private-call-id" not in payload and b"private-model" not in payload
        status = json.loads(payload)
        return tuple(status[field] for field in fields)

    with _running_http(paths) as port:
        assert read_status(port) == (0, 0.0)
        _start(ledger, "private-call-id")
        now[0] = 103.125
        assert read_status(port) == (1, 3.125)
        ledger.failed(ModelCallFailureParams("private-call-id", "test"))
        assert read_status(port) == (0, 0.0)


def test_shared_model_clock_is_sampled_once_for_all_active_ledgers(monkeypatch):
    now = [100.0]
    reads = []

    def shared_clock():
        reads.append(now[0])
        return now[0]

    monkeypatch.setattr(model_call_ledger, "_DEFAULT_MODEL_CALL_CLOCK", shared_clock)
    first = ModelCallLedger(context=ModelCallLedgerContext(shared_clock))
    second = ModelCallLedger(context=ModelCallLedgerContext(shared_clock))
    _start(first, "first")
    now[0] = 102.0
    _start(second, "second")
    now[0] = 105.0
    reads.clear()
    assert model_call_inflight_snapshot() == (2, 5.0)
    assert reads == [105.0]
    first.failed(ModelCallFailureParams("first", "test"))
    assert model_call_inflight_snapshot() == (1, 3.0)
    reference = weakref.ref(second)
    del second
    gc.collect()
    assert reference() is None
    assert model_call_inflight_snapshot() == (0, 0.0)


def test_process_model_stats_keep_bounded_candidates_behind_longest_call():
    now = [100.0]
    ledger = ModelCallLedger(ModelCallLedgerOptions(max_records=8, open_call_stale_seconds=1000),
                             ModelCallLedgerContext(lambda: now[0]))
    _start(ledger, "longest")
    for number in range(160):
        now[0] += 1
        call_id = f"short-{number}"
        _start(ledger, call_id)
        ledger.failed(ModelCallFailureParams(call_id, "test"))
    assert model_call_inflight_snapshot() == (1, 160.0)
    assert len(ledger._inflight.heap) <= 34
    ledger.failed(ModelCallFailureParams("longest", "test"))
    assert model_call_inflight_snapshot() == (0, 0.0)
    assert not ledger._inflight.heap


def test_private_timeline_matches_call_id_without_synthesizing_first_token(tmp_path):
    owner = tmp_path / "owner"
    owner.mkdir()
    gateway = tmp_path / "gateway"
    timestamp = time.time()
    task_id = "request-w13"
    request = gateway / "requests" / "done" / f"{task_id}.json"
    request.parent.mkdir(parents=True)
    request.write_text(json.dumps({"request_id": task_id, "created_at": timestamp}))
    inspector = TaskCallInspector(owner, owner_id="local/test")
    inspector.upsert_task_call(TaskCallRecord(task_id=task_id, owner_id="local/test", started_at=timestamp))
    inspector.append_round(task_id, {"round_id": "call-A", "run_id": "run-A", "model": "private-model",
                                     "started_at": timestamp + 1, "duration_ms": 50,
                                     "first_token_wait_ms": None, "unrelated_secret": "secret-value"})
    result = message_stage_timeline(gateway_root=gateway, request_id=task_id, owner_home=owner)
    correlated = [stage for stage in result["stages"] if stage.get("model_call_id")]
    assert [(stage["stage"], stage["model_call_id"], stage["run_id"]) for stage in correlated] == [
        ("model_call_started", "call-A", "run-A"), ("model_call_finished", "call-A", "run-A"),
    ]
    assert "secret-value" not in json.dumps(result)
    summary = message_stage_timeline(gateway_root=gateway, request_id=task_id, owner_home=owner, summary_only=True)
    assert summary["stages"] == [] and summary["summary"]["model_total_ms"] == 50


@pytest.mark.parametrize("next_write", [0, OSError("device write failed")])
def test_portable_append_does_not_ack_partial_record(tmp_path, monkeypatch, next_write):
    from agent_py_agent.agent.common import nofollow_fs

    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    target = tmp_path / "portable.jsonl"
    nofollow_fs.append_text_beneath(tmp_path, (target.name,), "seed\n")
    original = os.write

    def interrupted(fd, data):
        if bytes(data) == b"body\n":
            return original(fd, memoryview(data)[:2])
        if bytes(data) == b"dy\n":
            if isinstance(next_write, OSError):
                raise next_write
            return next_write
        return original(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", interrupted)
        with pytest.raises(OSError, match="short write|device write failed"):
            nofollow_fs.append_text_beneath(tmp_path, (target.name,), b"body\n")
    assert target.read_bytes() == b"seed\nbo"

    def short(fd, data):
        return original(fd, memoryview(data)[:2])

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", short)
        nofollow_fs.append_text_beneath(tmp_path, (target.name,), b"dy\n")
    assert target.read_bytes() == b"seed\nbody\n"
