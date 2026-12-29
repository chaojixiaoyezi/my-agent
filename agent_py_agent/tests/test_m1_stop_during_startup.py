"""启动期的管理命令只认本代。用同一进程分步交错，不启动服务、模型或信号处理器。"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_control as dc
from agent_py_agent.agent.gateway_parts import daemon_metadata as metadata
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.gateway_parts.status_rendering import gateway_readiness
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli import gateway_process as host
from agent_py_agent.cli import gateway_start_command as start
from agent_py_agent.cli import gateway_stop_command as stop
from agent_py_agent.cli import models, parser, subcommands_gateway
from agent_py_agent.cli.gateway_host_guard import HOSTING_GATEWAY_PID_ENV


def _noop(*args, **kwargs):
    pass


def _unexpected(*args, **kwargs):
    pytest.fail("启动中不应再派生或发送信号")


@pytest.fixture
def boot(tmp_path, monkeypatch):
    home = tmp_path / "home"
    paths = gateway_paths_from_root(tmp_path / "gateway")
    config = tmp_path / "agent.yaml"
    config.write_text(f"my_agent_home: {home}\ngateway_workspace: {paths.root}\n"
                      "model_backend: echo\ngateway_port: 0\nenable_plugins: false\n", encoding="utf-8")
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.delenv("MY_AGENT_DAEMON_LOG_PATH", raising=False)
    monkeypatch.setenv(HOSTING_GATEWAY_PID_ENV, "")
    identity = dc.build_process_identity()
    if metadata.complete_process_identity(identity) is None:
        pytest.skip("本平台不提供可核验的进程出生身份")
    phases, waits, cleanup = [], [], []
    state = SimpleNamespace(paths=paths, identity=identity, phases=phases, waits=waits, cleanup=cleanup)
    state.interrupt = ""

    def invoke(*command):
        # 模拟独立管理端，宿主工具的拒绝规则另有回归。
        with monkeypatch.context() as patch:
            patch.delenv(HOSTING_GATEWAY_PID_ENV, raising=False)
            return parser.main(["--config", str(config), "gateway", *command])

    def interrupt(phase):
        phases.append(phase)
        if phase != state.interrupt:
            return
        assert not gateway_readiness(paths).ready
        assert invoke("stop", "--timeout", "10", "--reason", "synthetic stop") == 0
        assert waits == [(os.getpid(), 10)]
        assert io.read_json_file(paths.stop_request)["target_process"] == identity

    def make_agent(args):
        interrupt("agent")
        return SimpleNamespace(root=tmp_path, config=args._gateway_frozen_config, home_paths=SimpleNamespace(root=home),
                               subagents=SimpleNamespace(workspace=tmp_path / "sub"))

    def recover(*args, **kwargs):
        interrupt("recovery")
        return SimpleNamespace(summary={"requeued": 0, "failed": 0}, load_errors=[])

    def background(context, stopped):
        if not loops._ready_for_background_work(context.cold_start_ready_event, stopped):
            return
        if state.interrupt == "first_tick":
            def tick():
                phases.append("first_tick")
                dc.write_targeted_gateway_stop_request(paths.pid, paths.stop_request, reason="synthetic stop",
                                                       target_pid=os.getpid(), expected_identity=identity)
                stopped.wait(5)
                return 1
            loops._run_background_main_ticks(SimpleNamespace(tick=tick), stopped, 1)

    service = host._run_gateway_service_loop

    def bounded(context, **kwargs):
        deadline = time.monotonic() + 5
        while not paths.stop_request.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        if not paths.stop_request.exists() or not dc.stop_request_targets_process(
            io.read_json_file(paths.stop_request), identity, process_started_at=context.process_started_at,
        ):
            raise AssertionError("遗漏本代停止请求")
        return service(context, **kwargs)

    def finish(request):
        request.stop_event.begin(cancel_active=True)
        remaining = host._join_gateway_loops(request)
        cleanup.append(remaining)
        dc.remove_pid_file_if_owned(paths.pid)
        dc.remove_gateway_stop_request_if_owned(paths.stop_request, identity,
                                               process_started_at=request.context.process_started_at)
        return {"drain_complete": not remaining, "alive_threads": remaining}

    state.invoke, state.interrupt_at = invoke, interrupt
    monkeypatch.setattr(start, "_spawn_gateway_process", _unexpected)
    monkeypatch.setattr(start, "terminate_pid", _unexpected)
    monkeypatch.setattr(stop, "terminate_pid", _unexpected)
    monkeypatch.setattr(stop, "wait_for_pid_exit", lambda pid, timeout: waits.append((pid, timeout)) or True)
    monkeypatch.setattr(host, "_heal_runtime_db_before_agent", lambda _: interrupt("db"))
    monkeypatch.setattr(host, "make_agent", make_agent)
    monkeypatch.setattr(host, "gateway_paths", lambda _: paths)
    monkeypatch.setattr(host, "_preflight_required_local_credential", lambda _: interrupt("preflight"))
    monkeypatch.setattr(host, "deployment_approval_migration_diagnostics", lambda **kw: ())
    monkeypatch.setattr(host, "recover_gateway_processing_slice", recover)
    monkeypatch.setattr(host, "_recover_gateway_stale_attempts",
                        lambda _: (interrupt("attempts") or {"count": 0, "error": None, "unidentified": []}))
    monkeypatch.setattr(models.GatewayRunContext, "older_data", SimpleNamespace(
        before_opening=lambda checkpoint: (interrupt("older_data"), checkpoint(""))))
    monkeypatch.setattr(host, "_start_gateway_http", lambda *_: interrupt("bind"))
    monkeypatch.setattr(host, "_gateway_heartbeat_loop", lambda *_: phases.append("heartbeat"))
    monkeypatch.setattr(host, "_gateway_background_main_loop", background)
    monkeypatch.setattr(host, "_run_gateway_service_loop", bounded)
    monkeypatch.setattr(host, "_cmd_gateway_run_cleanup", finish)
    for name in ("_apply_sqlite_capacity_limits", "_apply_capacity_auto",
                 "_install_health_meters", "_gateway_request_loop", "_configure_owner_capacity_maintenance",
                 "_install_gateway_signal_handlers", "_restore_gateway_signal_handlers", "_record_runtime_manifest",
                 "open_gateway_mcp_pool", "record_standalone_stop"):
        monkeypatch.setattr(host, name, _noop)
    return state


@pytest.mark.parametrize("phase", ["db", "agent", "preflight", "recovery", "attempts", "older_data", "bind", "first_tick"])
def test_stop_at_phase_exits_same_gateway(boot, phase):
    boot.interrupt = phase
    assert boot.invoke("run") == 0
    assert (boot.phases.count(phase) == 1 if phase == "first_tick" else boot.phases[-1] == phase)
    receipt = io.read_json_file(boot.paths.state)
    assert receipt["status"] == "stopped" and receipt["termination_kind"] == "planned_stop"
    assert receipt["exit_code"] == 0 and receipt["process_identity"] == boot.identity
    assert receipt["termination_reason"] == "synthetic stop"
    assert not boot.paths.pid.exists() and not boot.paths.stop_request.exists()
    assert boot.cleanup == ([[]] if phase in ("bind", "first_tick") else [])
    with standalone_lifecycle_guard(boot.paths.root) as held:
        held.require_held()


def test_start_reports_starting_generation_without_clearing_pending_stop(boot, monkeypatch, capsys):
    def overlap(args):
        boot.interrupt_at("db")
        before = boot.paths.stop_request.read_bytes()
        assert boot.invoke("start") == 0
        assert boot.invoke("start", "--force") == 0
        assert capsys.readouterr().out.count(f"正在启动 pid={os.getpid()}") == 2
        assert boot.paths.stop_request.read_bytes() == before

    boot.interrupt = "db"
    monkeypatch.setattr(host, "_heal_runtime_db_before_agent", overlap)
    assert boot.invoke("run") == 0
    assert boot.phases == ["db"]


def test_loader_is_deferred_until_registration(boot, monkeypatch):
    original = subcommands_gateway._load_gateway_host

    def observe():
        registration = dc.read_pid_record(boot.paths.pid)
        assert registration["status"] == "starting"
        assert metadata.complete_process_identity(registration) == boot.identity
        boot.interrupt_at("import")
        return original()

    monkeypatch.setattr(subcommands_gateway, "_load_gateway_host", observe)
    boot.interrupt = "import"
    assert boot.invoke("run") == 0
    assert boot.phases == ["import"] and not boot.paths.pid.exists()
    assert io.read_json_file(boot.paths.state)["termination_kind"] == "planned_stop"


def test_parent_seed_stop_accepted_before_db(boot, monkeypatch):
    monkeypatch.setattr(subcommands_gateway, "_load_gateway_host", _unexpected)
    paths = boot.paths
    dc.seed_gateway_pid_record(paths.pid, boot.identity, ["gateway", "run"], time.time())
    assert boot.invoke("stop", "--timeout", "10") == 0
    assert boot.invoke("run") == 0
    assert not boot.phases and not boot.cleanup
    assert io.read_json_file(paths.state)["termination_kind"] == "planned_stop"
    assert not paths.stop_request.exists() and not paths.pid.exists()


def test_different_birth_never_interrupts_startup(boot, monkeypatch):
    paths = boot.paths
    stale = {"target_process": {**boot.identity, "start_time": "older-birth"}, "requested_at": time.time() + 1}
    io.write_json_file_atomic(paths.stop_request, stale)

    def abort(args):
        assert io.read_json_file(paths.stop_request) == stale
        assert dc.get_running_pid(paths.pid) == os.getpid()
        raise LookupError("synthetic construction failure")

    monkeypatch.setattr(host, "make_agent", abort)
    with pytest.raises(LookupError, match="synthetic construction"):
        boot.invoke("run")
    assert not paths.pid.exists() and not paths.state.exists()
    assert io.read_json_file(paths.stop_request) == stale


def test_unverifiable_registration_and_retired_source_are_preserved(boot):
    paths = boot.paths
    paths.root.mkdir()
    paths.state.write_text(json.dumps({"pid": 1, "status": "stopped", "worker_count": 1, "c_run_id": "old"}))
    before = paths.state.read_bytes()
    assert boot.invoke("run") == 2
    assert not boot.phases and not paths.pid.exists() and paths.state.read_bytes() == before
    paths.state.unlink()
    # 容器重建后主机标识会变。生命周期锁证明没有服务在跑，这份旧登记不能让服务从此起不来，也不能被当成在运行。
    paths.pid.write_text(json.dumps(dict(boot.identity, host_id="other", kind="my-agent-gateway")))
    boot.interrupt = "db"
    assert boot.invoke("run") == 0
    assert boot.phases == ["db"]


@pytest.mark.parametrize("operation", ["start", "stop"])
def test_winner_after_empty_snapshot_is_not_lost(boot, monkeypatch, operation):
    from agent_py_agent.agent.gateway_parts import status_rendering

    paths = boot.paths
    paths.root.mkdir()
    writer = paths.pid.with_name(paths.pid.name + ".wlock")
    writer.touch(mode=0o600)
    previous = dc.read_pid_record_report
    delivered = []
    # start 先持启动槽核对旧记录；槽内没有别的启动者能登记，抢先者只可能出现在下一次读取之后。
    protected = ["start slot"] if operation == "start" else []

    def interleave(path):
        result = previous(path)
        if path == paths.pid and protected:
            protected.pop()
        elif path == paths.pid and not delivered:
            assert result.payload is None
            delivered.append(True)
            dc.seed_gateway_pid_record(paths.pid, boot.identity, ["gateway", "run"], time.time())
        return result

    monkeypatch.setattr(dc, "read_pid_record_report", interleave)
    if operation == "start":
        def become_ready(_):
            seed = dc.read_pid_record(paths.pid)
            assert seed["status"] == "starting" and metadata.complete_process_identity(seed) == boot.identity
            dc.finish_gateway_start(paths.pid, seed, ready=True)
            io.write_json_file_atomic(paths.state, {"pid": os.getpid(), "status": "running",
                                                    "process_identity": boot.identity, "started_at": time.time()})

        monkeypatch.setattr(status_rendering, "time", SimpleNamespace(
            time=time.time, monotonic=time.monotonic, sleep=become_ready))
    assert boot.invoke(operation) == 0
    assert delivered and dc.get_running_pid(paths.pid) == os.getpid()
    if operation == "stop":
        assert boot.waits and io.read_json_file(paths.stop_request)["target_process"] == boot.identity
    else:
        assert not paths.stop_request.exists() and gateway_readiness(paths).ready


@pytest.mark.parametrize("replacement", ["pid", "state"])
def test_late_abort_retains_replacement(boot, monkeypatch, replacement):
    paths = boot.paths
    generation = {**boot.identity, "start_time": "other-birth"}
    target = paths.pid if replacement == "pid" else paths.state
    new = ({**generation, "kind": "my-agent-gateway"} if replacement == "pid" else
           {"pid": os.getpid(), "status": "running", "process_identity": generation})

    def switched(args):
        boot.interrupt_at("db")
        io.write_json_file_atomic(target, new)

    boot.interrupt = "db"
    monkeypatch.setattr(host, "_heal_runtime_db_before_agent", switched)
    assert boot.invoke("run") == 2
    assert io.read_json_file(target) == new
    assert io.read_json_file(paths.stop_request)["target_process"] == boot.identity


def test_interrupted_checkpoint_stops_before_consuming_marker(boot, monkeypatch):
    from agent_py_agent.agent.conversation import background_restart_recovery as recovery

    marker = {"request_id": "synthetic", "cleanup_result": {"status": "update_checkpoint"}}
    monkeypatch.setattr(host, "take_restart_marker", lambda _, *, boot: marker)
    monkeypatch.setattr(host, "update_checkpoint_requested", lambda _: True)
    monkeypatch.setattr(recovery, "check_update_predecessor", _noop)

    def pages(*args, **kwargs):
        boot.interrupt_at("page")
        yield {"rejected": []}
        pytest.fail("中断后不应继续下一页")

    monkeypatch.setattr(recovery, "recover_update_pages", pages)
    boot.interrupt = "page"
    assert boot.invoke("run") == 0
    assert boot.phases[-1] == "page" and not boot.cleanup
    assert io.read_json_file(boot.paths.state)["termination_kind"] == "planned_stop"


def test_start_does_not_erase_other_stop_or_wait_under_pid_lock(boot, monkeypatch):
    paths = boot.paths
    previous = {"target_process": {**boot.identity, "start_time": "older-birth"}}
    io.write_json_file_atomic(paths.stop_request, previous)
    monkeypatch.setattr(start, "_spawn_gateway_process", lambda *a, **kw: SimpleNamespace(pid=os.getpid()))

    def observe(paths, process, **kwargs):
        assert process.pid == os.getpid() and io.read_json_file(paths.stop_request) == previous
        assert dc.read_pid_record(paths.pid)["status"] == "starting"
        assert dc.write_targeted_gateway_stop_request(
            paths.pid, paths.stop_request, reason="same generation", expected_identity=boot.identity,
            deadline=time.monotonic() + 1,
        )
        return True

    monkeypatch.setattr(start, "_wait_for_gateway_start_ready", observe)
    assert boot.invoke("start") == 0
    assert boot.invoke("run") == 0
    assert not boot.phases and not paths.pid.exists() and not paths.stop_request.exists()


def test_stop_timeout_does_not_signal_starting_gateway(boot, monkeypatch):
    paths = boot.paths
    dc.seed_gateway_pid_record(paths.pid, boot.identity, ["gateway", "run"], time.time())
    monkeypatch.setattr(stop, "wait_for_pid_exit", lambda *_: False)
    assert boot.invoke("stop", "--timeout", "0") == 2
    assert io.read_json_file(paths.stop_request)["target_process"] == boot.identity
    assert boot.invoke("run") == 0
    assert not boot.phases and io.read_json_file(paths.state)["termination_kind"] == "planned_stop"


@pytest.mark.parametrize("same", [True, False])
def test_seeded_predecessor_wait_only_observes_this_child(boot, monkeypatch, same):
    from agent_py_agent.cli import gateway_restart_handover as handover

    paths = boot.paths
    old_identity = {**boot.identity, "start_time": "prior"}
    io.write_json_file_atomic(paths.state, {"status": "running", "pid": os.getpid(),
                                           "process_identity": old_identity})
    dc.seed_gateway_pid_record(paths.pid, boot.identity, ["gateway", "run"], time.time())
    before = paths.state.read_bytes()
    old_request = {"target_process": old_identity, "reason": "old stop"}
    io.write_json_file_atomic(paths.stop_request, old_request)
    polls = []

    def wait(pid, timeout):
        polls.append(pid)
        if len(polls) == 1:
            if same:
                assert boot.invoke("stop", "--timeout", "10") == 0
            return False
        if same:
            pytest.fail("已收到本代 stop，不应再等前任")
        return True

    monkeypatch.setattr(handover, "wait_for_pid_exit", wait)
    if not same:
        def abort(args):
            raise LookupError("interrupted by fixture")

        monkeypatch.setattr(host, "_heal_runtime_db_before_agent", abort)
        with pytest.raises(LookupError):
            boot.invoke("run", "--after-pid", "90000000")
        assert len(polls) == 2 and io.read_json_file(paths.stop_request) == old_request
    else:
        assert boot.invoke("run", "--after-pid", "90000000") == 0
        assert len(polls) == 1 and not paths.stop_request.exists()
    assert not paths.pid.exists() and paths.state.read_bytes() == before


@pytest.mark.parametrize("phase", ["db", "page"])
def test_pending_upgrade_proof_and_replaced_stop_survive_interrupt(boot, monkeypatch, capsys, phase):
    from agent_py_agent.agent.conversation import background_restart_recovery as recovery
    from agent_py_agent.agent.gateway_parts import restart_service as restart
    from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest

    paths, pid = boot.paths, os.getpid()
    old = {**boot.identity, "start_time": "old-generation"}
    refs = [{"claim_id": "original", "pending_wake": "wake"}]
    cleanup = {"status": "update_checkpoint", "handover_allowed": True, "predecessor_exit_required": True,
               "checkpoint_count": len(refs), "checkpoint_digest": refs_digest(refs)}
    marker = {
        "schema": restart.COMPLETED_SCHEMA, "operation": "stop_for_update", "update_policy": restart.UPDATE_CHECKPOINT,
        "old_process_identity": old, "old_pid": pid, "old_process_started_at": 10,
        "target_process_identity": old, "target_pid": pid, "request_id": "upgrade", "drained_at": time.time(),
        "update_resume_refs": refs, "cleanup_result": cleanup,
    }
    paired = {"status": "stopped", "restart_request_id": "upgrade", "pid": pid, "process_identity": old,
              "started_at": 10, "cleanup_result": cleanup}
    completed = restart.restart_completed_path(paths)
    io.write_json_file_atomic(paths.state, paired)
    io.write_json_file_atomic(completed, marker)
    original = paths.state.read_bytes(), completed.read_bytes()
    live = metadata.process_identity_is_live

    def observe(identity):
        return False if identity == old else live(identity)

    def resume(*args):
        boot.interrupt_at("page")
        return ""

    replaced = {"target_process": old, "reason": "do not remove"}
    clear = dc.remove_gateway_stop_request_if_owned

    def replace_before_clear(path, *args, **kwargs):
        assert kwargs["expected"]["target_process"] == boot.identity
        io.write_json_file_atomic(path, replaced)
        return clear(path, *args, **kwargs)

    monkeypatch.setattr(metadata, "process_identity_is_live", observe)
    monkeypatch.setattr(recovery, "process_identity_is_live", observe)
    monkeypatch.setattr(recovery, "_recover_update_ref", resume)
    monkeypatch.setattr(dc, "remove_gateway_stop_request_if_owned", replace_before_clear)
    boot.interrupt = phase
    assert restart.consume_restart_marker(paths, old_pid_alive=_unexpected, consume=False) == marker
    assert boot.invoke("run") == 0 and boot.phases[-1] == phase
    assert not paths.pid.exists() and io.read_json_file(paths.stop_request) == replaced
    assert (paths.state.read_bytes(), completed.read_bytes()) == original
    line = next(line for line in capsys.readouterr().out.splitlines() if " phase=startup receipt=" in line)
    receipt = json.loads(line.split(" receipt=", 1)[1])
    assert receipt["status"] == "stopped" and receipt["exit_code"] == 0
    assert receipt["termination_kind"] == "planned_stop" and receipt["process_identity"] == boot.identity
    assert restart.consume_restart_marker(paths, old_pid_alive=_unexpected, expected_marker=marker) == marker
    assert not completed.exists()


def test_delivery_releases_both_sidecars_before_wait(boot, monkeypatch):
    paths = boot.paths
    dc.seed_gateway_pid_record(paths.pid, boot.identity, ["gateway", "run"], time.time())

    def wait(pid, timeout):
        assert pid == os.getpid() and timeout > 0
        assert io.read_json_snapshot(paths.stop_request).payload["target_process"] == boot.identity
        deadline = time.monotonic() + 1
        with dc._write_sidecar(paths.pid, deadline), dc._write_sidecar(paths.stop_request, deadline):
            return True

    monkeypatch.setattr(stop, "wait_for_pid_exit", wait)
    assert boot.invoke("stop", "--timeout", "10") == 0


@pytest.mark.parametrize("withdrawn", [False, True])
@pytest.mark.parametrize("exited", [False, True])
def test_stop_during_confirmed_shutdown_never_blocks_cleanup(boot, monkeypatch, withdrawn, exited):
    from agent_py_agent.cli.gateway_run_command import GatewayStartup

    paths = boot.paths
    boot.interrupt = "db"
    release = GatewayStartup.release

    def after_receipt(startup):
        receipt = io.read_json_snapshot(paths.state).payload
        assert receipt["status"] == "stopped" and receipt["process_identity"] == boot.identity
        assert not paths.stop_request.exists()
        if withdrawn:
            release(startup)
        assert paths.pid.exists() is not withdrawn
        waited = []

        def wait(pid, timeout):
            waited.append(pid)
            assert 0 < timeout <= 1
            # 正在退场的 Gateway 能拿到 PID 原锁，不受另一个停止命令阻塞。
            with dc._write_sidecar(paths.pid, time.monotonic() + 1):
                return exited

        monkeypatch.setattr(stop, "wait_for_pid_exit", wait)
        monkeypatch.setattr(stop, "STOP_BUDGET_SECONDS", 1.0)
        # 前一条请求正在完成清理。复用这把锁模拟尚未解锁，不启动另一个服务。
        with dc._write_sidecar(paths.stop_request, time.monotonic() + 1):
            result = boot.invoke("stop", "--timeout", "1")
        assert waited == [os.getpid()]
        assert result == (0 if exited else 2)
        assert not paths.stop_request.exists()
        assert io.read_json_snapshot(paths.state).payload == receipt
        if not withdrawn:
            release(startup)

    monkeypatch.setattr(GatewayStartup, "release", after_receipt)
    assert boot.invoke("run") == 0
    assert not paths.pid.exists()


@pytest.mark.parametrize("changed", ["host_id", "pid", "start_time", "started_at"])
def test_foreign_stop_receipt_cannot_suppress_new_request(boot, changed):
    paths = boot.paths
    started_at = time.time()
    dc.write_pid_record(paths.pid, process_identity=boot.identity, started_at=started_at)
    receipt = {"status": "stopped", "process_identity": dict(boot.identity), "exit_code": 0,
               "pid": os.getpid(), "started_at": started_at, "stopped_at": time.time(),
               "termination_kind": "planned_stop"}
    if changed == "started_at":
        receipt[changed] -= 100
    else:
        receipt["process_identity"][changed] = os.getpid() + 1 if changed == "pid" else "previous"
    io.write_json_file_atomic(paths.state, receipt)
    assert boot.invoke("stop", "--timeout", "10") == 0
    assert io.read_json_snapshot(paths.stop_request).payload["target_process"] == boot.identity
    assert io.read_json_snapshot(paths.state).payload == receipt


@pytest.mark.parametrize("replaced", [False, True])
def test_stop_retires_only_proven_stale_registration(boot, monkeypatch, replaced):
    paths = boot.paths
    prior = dict(boot.identity, start_time=1)
    dc.write_pid_record(paths.pid, process_identity=prior, started_at=time.time() - 60)
    monkeypatch.setattr(dc, "_process_start_observation", lambda *_: 2)

    def old_is_gone(identity):
        assert identity == prior
        if replaced:
            dc.write_pid_record(paths.pid, process_identity=boot.identity, started_at=time.time())
        return False

    monkeypatch.setattr(metadata, "process_identity_is_live", old_is_gone)
    assert boot.invoke("stop", "--timeout", "10") == 0
    assert not boot.waits and not paths.stop_request.exists()
    assert metadata.complete_process_identity(dc.read_pid_record(paths.pid)) == (boot.identity if replaced else None)


def test_unreadable_start_record_is_kept_aside_and_the_start_goes_on(boot, capsys):
    paths = boot.paths
    paths.root.mkdir()
    paths.pid.write_text("{")
    boot.interrupt = "db"
    assert boot.invoke("run") == 0
    assert boot.phases == ["db"]
    error = capsys.readouterr().err
    assert "damaged_record_set_aside" in error and "启动记录为空或不是本服务写的完整记录" in error
    assert "请先核对" not in error and "请检查" not in error
    assert [path.read_text() for path in paths.root.glob("gateway.pid.damaged-*")] == ["{"]


def test_receipt_arriving_while_waiting_preserves_normal_stop(boot, monkeypatch):
    paths = boot.paths
    started = time.time()
    dc.write_pid_record(paths.pid, process_identity=boot.identity, started_at=started)
    receipt = {"status": "stopped", "process_identity": boot.identity, "pid": os.getpid(),
               "started_at": started, "stopped_at": time.time(), "termination_kind": "planned_stop", "exit_code": 0}
    waits = []

    def wait(pid, timeout):
        assert pid == os.getpid()
        waits.append(timeout)
        if len(waits) == 1:
            io.write_json_file_atomic(paths.state, receipt)
            return False
        return True

    monkeypatch.setattr(stop, "wait_for_pid_exit", wait)
    assert boot.invoke("stop", "--timeout", "3") == 0
    assert len(waits) == 2 and sum(waits) <= stop.STOP_BUDGET_SECONDS
    assert io.read_json_snapshot(paths.state).payload == receipt


@pytest.mark.parametrize("field,value", [
    ("pid", None), ("exit_code", False), ("status", "running"), ("termination_kind", "planned_update_stop"),
    ("started_at", None), ("process_identity", None),
])
def test_incomplete_receipt_never_names_a_wait_target(boot, field, value):
    paths = boot.paths
    receipt = {"status": "stopped", "process_identity": boot.identity, "pid": os.getpid(), "started_at": 1,
               "stopped_at": time.time(), "termination_kind": "planned_stop", "exit_code": 0, field: value}
    io.write_json_file_atomic(paths.state, receipt)
    assert boot.invoke("stop") == 0
    assert not paths.stop_request.exists() and not boot.waits
    assert io.read_json_snapshot(paths.state).payload == receipt


def test_out_of_range_receipt_never_queries_a_process(boot, monkeypatch):
    identity = dict(boot.identity, pid=1 << 31)
    receipt = {"status": "stopped", "process_identity": identity, "pid": identity["pid"], "started_at": 1,
               "stopped_at": time.time(), "termination_kind": "planned_stop", "exit_code": 0}
    io.write_json_file_atomic(boot.paths.state, receipt)
    monkeypatch.setattr(metadata, "process_identity_is_live", _unexpected)
    assert boot.invoke("stop") == 0
    assert not boot.waits and not boot.paths.stop_request.exists()
    assert io.read_json_snapshot(boot.paths.state).payload == receipt
