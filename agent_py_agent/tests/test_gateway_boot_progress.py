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


def test_a_configured_service_root_is_used_as_written(boot, tmp_path):
    """配置里写的服务目录原样使用。它自己是链接时，和一直以来一样说明原因、不启动，不换成链接背后的路径去启动。"""
    from agent_py_agent.cli.common import cold_gateway_paths

    moved = tmp_path / "moved"
    moved.mkdir()
    boot.paths.root.symlink_to(moved, target_is_directory=True)
    assert boot.invoke("run") == 2
    assert not boot.phases and all(entry.name.endswith("lock") for entry in moved.iterdir())
    args = SimpleNamespace(config=str(tmp_path / "agent.yaml"))
    assert cold_gateway_paths(args).root == boot.paths.root
    for relative in ("owners/local/main", "owners/providers/feishu/users/ou_7"):
        owner = tmp_path / relative
        owner.mkdir(parents=True)
        (owner / "service").symlink_to(moved, target_is_directory=True)
        (tmp_path / "agent.yaml").write_text(f"gateway_workspace: {owner}/service\nmodel_backend: echo\n")
        assert cold_gateway_paths(args).root == owner / "service"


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


@pytest.mark.skipif(os.name != "posix", reason="getrusage 是 POSIX 接口")
def test_polling_workers_never_extends_their_deadline(boot, monkeypatch):
    import resource
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.gateway_parts.status_rendering import StartupWatch
    from agent_py_agent.cli.models import GatewayRunContext

    pulses, deadlines = [], []
    monkeypatch.setattr(run._StartingHeartbeat, "start", lambda heartbeat: pulses.append(heartbeat))

    def wait_for_workers(checkpoint):
        main = threading.current_thread()
        watch = StartupWatch()
        usage = SimpleNamespace(ru_utime=40., ru_stime=0., ru_inblock=0)
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as observer:
            patch.setattr(resource, "getrusage", lambda _who: usage)
            patch.setattr(run.time, "thread_time", lambda: poll if threading.current_thread() is main else 0.)
            for i in range(281):
                poll = 1 + i / 1000
                usage.ru_utime = 40 + poll + (2 if i == 280 else 0)
                checkpoint("等待工作线程")
                if i % 20 == 0:
                    sample = observer.submit(pulses[0].snapshot, reporting=True).result()
                    deadlines.append(watch.observe(sample, i / 2))

    monkeypatch.setattr(GatewayRunContext.older_data, "before_opening", wait_for_workers)
    boot.interrupt = "bind"
    assert boot.invoke("run") == 0
    assert deadlines == [120] * 14 + [260]


@pytest.mark.parametrize("case", ["slow", "expired", "replaced", "alive"])
def test_handover_age_is_fixed_at_takeover_and_authority_rechecked(boot, monkeypatch, case):
    import time

    from agent_py_agent.agent.gateway_parts import daemon_metadata, restart_service
    from agent_py_agent.cli import gateway_process as host
    from agent_py_agent.cli import gateway_restart_handover as handover

    paths = boot.paths
    old = {**boot.identity, "pid": 88}
    checked, before_open, receipts = [], [], []
    original_live = daemon_metadata.process_identity_is_live
    clock = SimpleNamespace(monotonic=time.monotonic, perf_counter_ns=time.perf_counter_ns, sleep=time.sleep,
                            now=time.time() - (610 if case == "expired" else 0))
    clock.time = lambda: clock.now
    monkeypatch.setattr(restart_service, "time", clock)

    def live(identity):
        if identity == old:
            checked.append(clock.now)
            return case == "alive" and bool(before_open)
        return original_live(identity)

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", live)
    marker = restart_service.mark_restart_drained(
        paths, {"request_id": "gwrestart-slow"}, old_pid=88, old_process_identity=old,
        old_process_started_at=100., active_turns_at_exit=0,
        cleanup_result={"status": "clean_drain", "handover_allowed": True},
    )
    completed = restart_service.restart_completed_path(paths)
    clock.now = time.time()

    def opening(args):
        before_open.append(len(checked))
        assert io.read_json_file(completed) == marker
        if case == "replaced":
            io.write_json_file_atomic(completed, {**marker, "request_id": "gwrestart-other"})
        for _ in range(61):
            clock.now += 10

    serve = host._run_gateway_service_loop

    def wait_for_cli(context, **kwargs):
        state = io.read_json_file(paths.state)
        result = handover._wait_for_cli_restart(paths, 88, "gwrestart-slow", 0, ready_timeout=0)
        receipts.append((state.get("restart_request_id"), result))
        return serve(context, **kwargs)

    monkeypatch.setattr(host, "_heal_runtime_db_before_agent", opening)
    monkeypatch.setattr(host, "_run_gateway_service_loop", wait_for_cli)
    boot.interrupt = "first_tick"
    if case in {"replaced", "alive"}:
        with pytest.raises(RuntimeError, match="交接标记"):
            boot.invoke("run")
        assert not receipts and completed.exists()
    else:
        assert boot.invoke("run") == 0
        assert receipts == ([("gwrestart-slow", 0)] if case == "slow" else [(None, 2)])
        assert completed.exists() == (case == "expired")
    assert before_open[0] > 0
