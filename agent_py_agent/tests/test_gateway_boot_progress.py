"""在共享库打开之前就能观察本代，心跳本身不能给卡住的启动续时。"""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.user_space import gateway_db_rescue
from agent_py_agent.cli import gateway_run_command as run
from agent_py_agent.cli import subcommands_gateway
from agent_py_agent.tests.test_m1_stop_during_startup import boot as boot


def test_first_database_sees_same_process_starting(boot, monkeypatch):
    snapshots = []
    load = subcommands_gateway._load_gateway_host
    open_records = gateway_db_rescue.open_gateway_records

    def importing():
        snapshots.append(io.read_json_file(boot.paths.state))
        return load()

    def record(*args, **kwargs):
        snapshots.extend(io.read_json_file(path) for path in (boot.paths.state, boot.paths.heartbeat))
        return open_records(*args, **kwargs)

    monkeypatch.setattr(subcommands_gateway, "_load_gateway_host", importing)
    monkeypatch.setattr(gateway_db_rescue, "open_gateway_records", record)
    boot.interrupt = "db"
    assert boot.invoke("run") == 0
    initial, state, pulse = snapshots
    assert initial["started_at"] == state["started_at"] == pulse["started_at"]
    for row in snapshots:
        assert row["status"] == "starting"
        assert row["pid"] == os.getpid() and row["process_identity"] == boot.identity
        assert row["starting_step"] and row["cpu_seconds"] >= 0
        if os.name == "posix":
            assert row["read_blocks"] >= 0
    assert not any(t.name == "gateway-starting" for t in threading.enumerate())


@pytest.mark.skipif(os.name != "posix", reason="getrusage 是 POSIX 接口")
def test_a_blocking_open_still_reports_real_work(boot, monkeypatch):
    import resource

    reported = []
    changed = threading.Event()
    usage = SimpleNamespace(ru_utime=7., ru_stime=3., ru_inblock=10)
    worker = SimpleNamespace(ru_inblock=0)
    own = [0.]
    write = io.write_json_file_atomic
    monkeypatch.setattr(resource, "RUSAGE_THREAD", 1, raising=False)
    monkeypatch.setattr(resource, "getrusage", lambda who: usage if who == resource.RUSAGE_SELF else worker)
    monkeypatch.setattr(run.time, "thread_time", lambda: own[0])

    def capture(path, payload, **kwargs):
        write(path, payload, **kwargs)
        if path == boot.paths.heartbeat and payload.get("status") == "starting":
            if threading.current_thread().name == "gateway-starting" and payload["starting_step"] == "打开网关数据库":
                reported.append(payload)
                own[0] += .1
                usage.ru_utime += .1
                worker.ru_inblock += 8
                usage.ru_inblock += 8
                if len(reported) == 2:
                    usage.ru_inblock += 25
                if len(reported) == 3:
                    changed.set()

    monkeypatch.setattr(io, "write_json_file_atomic", capture)
    monkeypatch.setattr(run, "GATEWAY_HEARTBEAT_INTERVAL_SECONDS", .03, raising=False)
    open_records = gateway_db_rescue.open_gateway_records

    def blocked(*args, **kwargs):
        assert changed.wait(3)
        return open_records(*args, **kwargs)

    boot.interrupt = "db"
    monkeypatch.setattr(gateway_db_rescue, "open_gateway_records", blocked)
    assert boot.invoke("run") == 0
    first, next_tick, resumed = reported[:3]
    assert first["starting_step"] == next_tick["starting_step"] == resumed["starting_step"]
    assert first["cpu_seconds"] == next_tick["cpu_seconds"] == resumed["cpu_seconds"]
    assert next_tick["read_blocks"] == first["read_blocks"]
    assert resumed["read_blocks"] == first["read_blocks"] + 25
