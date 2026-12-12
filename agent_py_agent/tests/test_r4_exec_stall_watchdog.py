"""用真实执行线程、可控 CPU 计数与隔离网关日志检验满池停滞诊断。"""
from __future__ import annotations

import json
import math
import os
import stat
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.common import directory_lock
from agent_py_agent.agent.gateway_parts import hang_diagnostics
from agent_py_agent.agent.observability import gateway_exec_stall as stall
from agent_py_agent.agent.observability.telemetry_ledger import ToolTelemetryLedger
from agent_py_agent.agent.settings import config as settings
from agent_py_agent.agent.settings.parameter_registry import parameter_registry, running_value


@contextmanager
def _held_worker(pool, watch, private_path):
    ready = Future()
    release = threading.Event()

    def run():
        with watch.worker():
            outer = stall.mark_wait("json.thread", path=private_path)
            try:
                inner = stall.mark_wait("sqlite.writer", path=private_path)
                stall.restore_wait(inner)
                ready.set_result(threading.get_native_id())
                release.wait()
            finally:
                stall.restore_wait(outer)

    future = pool.submit(run)
    try:
        yield ready.result(timeout=10)
    finally:
        release.set()
        future.result(timeout=10)


def test_full_workers_report_once_and_rearm_after_an_unobserved_exit(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("自动诊断读取了其他线程帧或进入人工转储流程")

    monkeypatch.setattr(sys, "_current_frames", forbidden)
    monkeypatch.setattr(hang_diagnostics, "write_python_thread_dump", forbidden)
    monkeypatch.setattr(hang_diagnostics, "capture_gateway_hang_facts", forbidden)
    private_path = tmp_path / "owner-private-marker" / "request-private-marker.db"
    watch = stall.ExecStallWatch(cap=2, seconds=60, cpu_cores=0.5)
    low_cpu = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        with _held_worker(pool, watch, private_path) as first:
            assert watch.sample(read_cpu=forbidden) is None
            with _held_worker(pool, watch, private_path) as second:
                assert first != second
                low_cpu.update({first: 0, second: 0})
                # 取整数秒起点，避免 IEEE-754 浮点精度使 (origin + 162) - (origin + 102) 略小于 60.0。
                origin = float(math.ceil(time.monotonic()))
                assert watch.sample(origin, low_cpu.get) is None
                assert watch.sample(origin + 40, low_cpu.get) is None
                assert watch.sample(origin + 61, lambda tid: None if tid == first else 0) is None
                assert watch.sample(origin + 62, low_cpu.get) is None
                assert watch.sample(origin + 100, low_cpu.get) is None
                # 2 秒内两个工位各消耗 0.5 核秒，刚好达到合计 0.5 核，低负载窗口须重计。
                low_cpu.update({first: 500_000_000, second: 500_000_000})
                assert watch.sample(origin + 102, low_cpu.get) is None
                assert watch.sample(origin + 161, low_cpu.get) is None
                event = watch.sample(origin + 162, low_cpu.get)
                _assert_event(event, {first, second})
                hang_diagnostics.write_exec_stall_record(tmp_path, event)
                assert watch.sample(origin + 300, lambda tid: None) is None
                assert watch.sample(origin + 400, low_cpu.get) is None

            # 心跳没有在两名 worker 之间采到低谷；同一池线程立即领新 body 也须认出这一代换班。
            with _held_worker(pool, watch, private_path) as replacement:
                low_cpu[replacement] = 500_000_000
                assert watch.sample(origin + 500, low_cpu.get) is None
                assert watch.sample(origin + 559, low_cpu.get) is None
                second_event = watch.sample(origin + 560, low_cpu.get)
                _assert_event(second_event, {first, replacement})
                hang_diagnostics.write_exec_stall_record(tmp_path, second_event)
                assert watch.sample(origin + 660, low_cpu.get) is None

    path = tmp_path / hang_diagnostics.GATEWAY_HANG_DUMP_FILENAME
    text = path.read_text(encoding="utf-8")
    assert str(tmp_path) not in text
    assert "owner-private-marker" not in text and "request-private-marker" not in text
    records = [json.loads(line) for line in text.splitlines()]
    assert [record["event"] for record in records] == ["gw_exec_low_cpu_saturation"] * 2
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _assert_event(event, expected_tids):
    assert event is not None
    assert event["event"] == "gw_exec_low_cpu_saturation"
    assert event["busy"] == event["cap"] == 2
    assert event["cpu_cores"] == 0
    assert event["threshold_seconds"] == 60
    assert event["low_cpu_seconds"] == pytest.approx(60)
    rows = event["workers"]
    assert len(rows) == 2 and {row["tid"] for row in rows} == expected_tids
    assert {row["kind"] for row in rows} == {"json.thread"}
    assert len({row["path_digest"] for row in rows}) == 1
    for row in rows:
        module, function, line = row["owner_code_site"]
        assert module == __name__ and function == "run" and line > 0


def test_zero_seconds_never_registers_or_samples_worker(tmp_path):
    watch = stall.ExecStallWatch(cap=1, seconds=0, cpu_cores=0.5)
    with watch.worker():
        token = stall.mark_wait("sqlite.writer", path=tmp_path / "not-published")
        try:
            assert token is None
            assert watch.sample(0, lambda tid: pytest.fail("关闭时不应采样 CPU")) is None
            assert watch.sample(1_000, lambda tid: pytest.fail("关闭时不应采样 CPU")) is None
        finally:
            stall.restore_wait(token)


@pytest.mark.parametrize(("key", "default", "override", "unit"), [
    ("gateway_exec_stall_seconds", 60.0, 0.0, "秒"),
    ("gateway_exec_stall_cpu_cores", 0.5, 0.25, "核"),
])
def test_exec_stall_limits_are_deployment_only_and_restart_bound(tmp_path, key, default, override, unit):
    spec = parameter_registry()[key]
    assert (spec.source, spec.tier, spec.effect, spec.unit) == ("agent", "deployment", "restart_gateway", unit)
    assert not spec.writable and not spec.user_editable
    bundled = Path(settings.__file__).parents[2] / "config" / "agent_config.yaml"
    assert running_value(spec, settings.load_config(bundled)) == running_value(spec, settings.AgentConfig()) == default
    path = tmp_path / "agent_config.yaml"
    path.write_text(f"{key}: {override}\n", encoding="utf-8")
    actual = settings.load_config(path)
    assert running_value(spec, actual) == override
    assert not any(key in warning for warning in actual.config_warnings)
    invalid = (-1, True, float("nan"), float("inf"))
    if key == "gateway_exec_stall_cpu_cores":
        invalid += (0,)
    for value in invalid:
        with pytest.raises(ValueError, match=key):
            settings.AgentConfig(**{key: value})


@pytest.mark.skipif(sys.platform not in {"darwin", "linux", "win32"}, reason="当前平台没有原生线程 CPU 读口")
def test_reads_live_native_thread_cpu_before_and_after_bounded_work():
    ready = Future()
    compute = threading.Event()
    complete = threading.Event()
    release = threading.Event()

    def run():
        ready.set_result(threading.get_native_id())
        compute.wait()
        finish = time.thread_time() + 0.10
        while time.thread_time() < finish:
            pass
        complete.set()
        release.wait()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        try:
            tid = ready.result(timeout=10)
            before = stall.thread_cpu_ns(tid)
            compute.set()
            assert complete.wait(10)
            after = stall.thread_cpu_ns(tid)
            assert before is not None and after is not None
            assert after - before >= 50_000_000
        finally:
            compute.set()
            release.set()
            future.result(timeout=10)

def test_dispatcher_lock_wait_reaches_private_log_and_public_status(tmp_path, monkeypatch):
    from agent_py_agent.agent.concurrency.lock_order import LockLevel, ordered_lock
    from agent_py_agent.agent.gateway_parts.loop_health import GatewayLoopHealth
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.observability import health_metrics
    from agent_py_agent.cli import gateway_loops
    from agent_py_agent.cli.models import GatewayRunContext
    from agent_py_agent.tests.test_gateway_identity_trust import _server
    from agent_py_agent.tests.test_r4_dispatch_prepared_publish import _original_claim
    from agent_py_agent.tests.test_v13_w2_status_result_contract import _wire

    monkeypatch.setattr(gateway_loops, "loop_health", GatewayLoopHealth())
    monkeypatch.setitem(health_metrics._health_providers, "execution", {})
    server = _server(tmp_path)
    paths = gateway_paths_from_root(server.paths.root)
    server.agent.config.gateway_global_inflight_limit = 1
    server.agent.config.gateway_exec_stall_seconds = 0.05
    ctx = GatewayRunContext(server.agent, paths, tmp_path / "agent_config.yaml")
    dispatcher = gateway_loops._RequestDispatcher(ctx, paths)
    attempted = threading.Event()
    native = threading.RLock()
    private_path = tmp_path / "private-test-owner" / "blocked.json"

    class ObservedLock:
        def acquire(self, **options):
            attempted.set()
            return native.acquire(**options)

        release = native.release

    def steps():
        with ordered_lock(LockLevel.T, ObservedLock(), observed_path=private_path) as acquired:
            assert acquired
        yield from ()

    claim = _original_claim(paths.root, "one-stalled-body")
    dump = paths.root / hang_diagnostics.GATEWAY_HANG_DUMP_FILENAME
    try:
        with native:
            pending = dispatcher._continuations.submit(claim, steps)
            assert attempted.wait(10)
            deadline = time.monotonic() + 10
            while not dump.exists():
                gateway_loops._write_gateway_heartbeat(paths, server.agent, status="running", pid=os.getpid(), context=ctx)
                assert time.monotonic() < deadline
                time.sleep(0.02)
            server.start()
            try:
                deadline = time.monotonic() + 10
                while True:
                    code, packet = _wire(server, "/status", credential="")
                    assert code == 200
                    health = packet.get("health", {})
                    row = health.get("runtime", {}).get("execution", {}).get("gw_exec_stall", {})
                    if row.get("episode_reported"):
                        break
                    assert time.monotonic() < deadline, packet.get("snapshot")
                    time.sleep(0.02)
                assert row.keys() == {"busy", "cap", "cpu_cores", "low_cpu_seconds", "episode_reported", "sample_age_seconds"}
                assert row["busy"] == row["cap"] == 1 and 0 <= row["cpu_cores"] < server.agent.config.gateway_exec_stall_cpu_cores
                assert row["low_cpu_seconds"] >= server.agent.config.gateway_exec_stall_seconds
                assert "private-test-owner" not in json.dumps(health)
                record, = map(json.loads, dump.read_text(encoding="utf-8").splitlines())
                worker, = record["workers"]
                assert (worker["kind"], worker["level"]) == ("json.thread", "T")
                assert worker["owner_code_site"][1] == "steps" and worker["path_digest"]
                assert str(private_path) not in json.dumps(record)
            finally:
                server.stop()
        pending.result(timeout=10)
    finally:
        dispatcher.shutdown()
        gateway_loops._record_request_loop_exit(ctx, "test.gw_exec", None)



def test_tool_commit_reports_the_owner_directory_wait(tmp_path, monkeypatch):
    parts = ("data", "telemetry")
    directory = tmp_path.joinpath(*parts)
    directory.mkdir(parents=True, mode=0o700)
    lock_name = ".telemetry.lock"
    about_to_acquire = threading.Event()
    watch = stall.ExecStallWatch(cap=1, seconds=60, cpu_cores=0.5)
    original_acquire = directory_lock._acquire_mutex

    def observe_acquire(*args, **kwargs):
        about_to_acquire.set()
        return original_acquire(*args, **kwargs)

    def append():
        with watch.worker():
            return ToolTelemetryLedger(tmp_path).record_tool_call(
                {"call_id": "tool-read", "tool_name": "read_file"},
            )

    with ThreadPoolExecutor(1) as workers:
        with directory_lock.locked_private_directory(tmp_path, relative_parts=parts, lock_name=lock_name):
            monkeypatch.setattr(directory_lock, "_acquire_mutex", observe_acquire)
            pending = workers.submit(append)
            assert about_to_acquire.wait(timeout=5)
            origin = time.monotonic()
            assert watch.sample(origin, lambda _: 0) is None
            stalled = watch.sample(origin + 61, lambda _: 0)
            assert stalled is not None
            worker, = stalled["workers"]
            assert worker["kind"] == "directory_thread_lock"
            assert worker["owner_code_site"][1] == "record_tool_call"
            assert worker["path_digest"]
            assert str(tmp_path) not in json.dumps(stalled)
            assert not (directory / "tool_calls.jsonl").exists()
        assert pending.result(timeout=5).call_id == "tool-read"
    assert len((directory / "tool_calls.jsonl").read_text().splitlines()) == 1


def test_wait_slot_is_native_thread_local_and_restores_nested_scope():
    assert type(stall._local) is threading.local
    assert stall.mark_wait("unregistered") is None
    watch = stall.ExecStallWatch(cap=1, seconds=1, cpu_cores=1)
    with watch.worker(), watch.worker():
        token = stall.mark_wait("outer")
        assert token is not None
        nested = stall.mark_wait("inner")
        stall.restore_wait(nested)
        assert token[0].wait.kind == "outer"
        stall.restore_wait(token)
    assert stall.mark_wait("exited") is None
