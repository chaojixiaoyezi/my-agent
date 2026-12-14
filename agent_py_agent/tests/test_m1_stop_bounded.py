"""停机展示不得占用交接时间，也不能把未盘点的资源登记成零。"""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import daemon_metadata, io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.cli import gateway_process as gateway
from agent_py_agent.cli.parser import build_parser


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_synthetic"])
def owner(tmp_path, request):
    root = tmp_path / "owners" / request.param
    root.mkdir(parents=True)
    return root


@pytest.fixture
def cli(owner, monkeypatch):
    paths = gateway_paths_from_root(owner / "gateway")
    paths.root.mkdir()
    agent = SimpleNamespace(config=SimpleNamespace(gateway_stop_timeout=37), root=owner,
                            home_paths=SimpleNamespace(owner_home_dir=owner))
    identity = {"pid": 123, "start_time": "synthetic", "host_id": "fixture"}
    monkeypatch.setattr(gateway, "make_lightweight_cli_agent_context", lambda *a, **kw: agent)
    monkeypatch.setattr(gateway, "gateway_paths", lambda _: paths)
    io.write_json_file_atomic(paths.pid, {**identity, "kind": "my-agent-gateway"})
    monkeypatch.setattr(gateway, "get_running_pid", lambda *_, **kw: identity["pid"])
    monkeypatch.setattr(gateway, "refuse_stopping_hosting_gateway", lambda _: False)
    monkeypatch.setattr(gateway, "_background_processes_for_stop", lambda *_: pytest.fail("serial scan"))
    monkeypatch.setattr(gateway, "terminate_pid", lambda *_: pytest.fail("signal"))
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda value: value == identity)
    dispatch = Mock(return_value={"target_process": identity})
    monkeypatch.setattr(gateway, "write_targeted_gateway_stop_request", dispatch)
    wait = Mock(return_value=True)
    monkeypatch.setattr(gateway, "wait_for_pid_exit", wait)
    return SimpleNamespace(paths=paths, agent=agent, identity=identity, dispatch=dispatch, wait=wait)


@pytest.mark.parametrize("flags,expected", [(["--timeout", "3", "--kill"], 3), (["--timeout", "10"], 10), ([], 15)])
def test_deploy_stop_posts_without_inventory(cli, flags, expected, capsys):
    args = build_parser().parse_args(["gateway", "stop", *flags])
    assert gateway.cmd_gateway_stop(args) == 0
    assert cli.wait.call_count == cli.dispatch.call_count == 1
    assert 0 < cli.wait.call_args.args[1] <= expected
    assert cli.dispatch.call_args.kwargs["target_pid"] == cli.identity["pid"]
    assert "未盘点" in capsys.readouterr().out


def test_explicit_background_preserves_exact_selection(cli, monkeypatch):
    facts = [{"session_id": "bg-probe", "root_task_id": "test-task", "attempt_id": "test-attempt"}]
    read = Mock(return_value=(facts, []))
    stop = Mock(return_value=[{"session_id": "bg-probe", "stopped": True}])
    monkeypatch.setattr(gateway, "_background_processes_for_stop", read)
    monkeypatch.setattr(gateway, "stop_background_processes", stop)
    args = build_parser().parse_args(["gateway", "stop", "--stop-background"])
    assert gateway.cmd_gateway_stop(args) == 0
    read.assert_called_once_with(cli.agent)
    assert stop.call_args.args[1] == facts


def test_full_budget_does_not_renew_for_term(cli, monkeypatch):
    observed = []
    monkeypatch.setattr(gateway, "_background_processes_for_stop", lambda *_: ([], []))
    monkeypatch.setattr(gateway, "terminate_pid", lambda pid: observed.append(pid))

    def wait(pid, seconds):
        return False

    cli.wait.side_effect = wait
    args = build_parser().parse_args(["gateway", "stop", "--timeout", "12"])
    assert gateway.cmd_gateway_stop(args) == 2
    assert observed == [cli.identity["pid"]]
    assert sum(call.args[1] for call in cli.wait.call_args_list) <= 15
    assert not cli.paths.state.exists()


@pytest.mark.parametrize("alive", [None, False])
def test_unknown_or_replaced_target_never_gets_term(cli, monkeypatch, alive):
    monkeypatch.setattr(gateway, "_background_processes_for_stop", lambda *_: ([], []))
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _: alive)
    cli.wait.return_value = False
    args = build_parser().parse_args(["gateway", "stop", "--timeout", "3", "--kill"])
    assert gateway.cmd_gateway_stop(args) == (0 if alive is False else 2)
    assert not cli.paths.state.exists()


@pytest.mark.parametrize("replacement", [False, True])
def test_late_term_does_not_overwrite_proof_or_successor(cli, monkeypatch, replacement):
    monkeypatch.setattr(gateway, "_background_processes_for_stop", lambda *_: ([], []))
    identity = dict(cli.identity, start_time="successor") if replacement else cli.identity
    state = {"pid": identity["pid"], "process_identity": identity,
             "status": "running" if replacement else "failed", "drain_proof": {"status": "durable"}}
    io.write_json_file_atomic(cli.paths.state, state)
    # 等待开始时 PID 仍绑定老进程。TERM 发出后才切代，旧 CLI 的末写不能覆盖新证据。
    def retire(pid):
        assert pid == cli.identity["pid"]
        cli.paths.pid.write_text("successor")
    cli.wait.side_effect = [False, True]
    monkeypatch.setattr(gateway, "terminate_pid", retire)
    args = build_parser().parse_args(["gateway", "stop", "--timeout", "3"])
    assert gateway.cmd_gateway_stop(args) == 0
    assert io.read_json_file(cli.paths.state) == state
    assert cli.paths.pid.read_text() == "successor"


def test_budgeted_session_count_reports_unknown_not_zero(owner, monkeypatch):
    store = process_session_store_root(owner, owner)
    store.mkdir(parents=True)
    for i in range(100):
        (store / f"bg-fixture-{i}.json").write_text("{}")
    agent = SimpleNamespace(root=owner, home_paths=SimpleNamespace(owner_home_dir=owner),
                            tools=SimpleNamespace(workspace_root=owner, owner_scope_root=owner))
    stop = gateway._GatewayHostStop()
    stop.cleanup_deadline = time.monotonic() + 4
    request = SimpleNamespace(context=SimpleNamespace(agent=agent), stop_event=stop)
    from agent_py_agent.agent.gateway_parts import background_sessions

    monkeypatch.setattr(background_sessions, "surviving_background_sessions", lambda _: pytest.fail("full scan"))
    assert gateway._record_surviving_background_sessions(request) is None
    monkeypatch.setattr(ProcessSessionStore, "_load_records_projection_cached",
                        lambda *a, **kw: pytest.fail("expired scan"))
    stop.cleanup_deadline = time.monotonic() - 1
    assert gateway._record_surviving_background_sessions(request) is None


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("launch", ["default", "ready", "aborted"])
def test_deferred_session_inventory_requires_fresh_exact_proof(tmp_path, monkeypatch, broken, launch):
    from agent_py_agent.agent.gateway_parts import standalone_stop_writer as writer
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.tests.test_gateway_standalone_migration import stopped_home

    case = stopped_home(tmp_path, monkeypatch)
    cleanup = dict(io.read_json_file(case.paths.state)["standalone_stop"]["cleanup"],
                   surviving_background_sessions=None, background_session_scan_deferred=True)
    with standalone_lifecycle_guard(case.paths.root) as held, monkeypatch.context() as patch:
        patch.setattr(writer, "standalone_inventory", lambda *a, **kw: pytest.fail("synchronous inventory"))
        state = writer.record_standalone_stop(case.context, held, cleanup)
    fact = state["standalone_stop"]
    assert fact["sources"] is None and fact["model_calls_drained"] is True
    assert fact["cleanup"]["surviving_background_sessions"] is None
    assert fact["cleanup"]["background_session_scan_deferred"] is True
    before = case.input.read_bytes()
    if broken:
        (case.native_root / "bg-unreadable.json").write_text("{}")
    identity = {**fact["process_identity"], "pid": os.getpid() + 1}
    state.update(pid=identity["pid"], process_identity=identity)
    fact["process_identity"] = identity
    io.write_json_file_atomic(case.paths.state, state)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _: False)
    observed = []

    def verify(home):
        assert not io.gateway_lock_writers_drained(case.paths)
        observed.append(threading.current_thread())
        return writer.recheck_stop_inventory(case.paths, case.config, home)

    retirement = io.gateway_lock_retirement_scope if launch == "default" else io.gateway_startup_retirement_scope
    with standalone_lifecycle_guard(case.paths.root) as held, retirement(
        case.paths, held, recheck_inventory=verify,
    ) as drained:
        assert not drained
        if launch != "default":
            io.start_gateway_lock_inventory(case.paths, object())
            assert not observed and not io.gateway_lock_writers_drained(case.paths)
        if launch == "ready":
            io.start_gateway_lock_inventory(case.paths, held)
            io.start_gateway_lock_inventory(case.paths, held)
        if launch != "aborted":
            end = time.monotonic() + 5
            while not observed and time.monotonic() < end:
                time.sleep(.01)
            assert observed
            observed[0].join(10)
            assert not observed[0].is_alive()
            assert io.gateway_lock_writers_drained(case.paths) is not broken
    io.start_gateway_lock_inventory(case.paths, held)
    assert len(observed) == (0 if launch == "aborted" else 1)
    assert not io.gateway_lock_writers_drained(case.paths)
    assert case.input.read_bytes() == before


def test_unsettled_work_keeps_original_owner_and_unknown_effects(owner):
    paths = gateway_paths_from_root(owner / "gateway")
    paths.root.mkdir()
    context = SimpleNamespace(process_identity={"pid": os.getpid(), "host_id": "fixture", "start_time": "start"},
                              process_started_at=3.0)
    blocked = {"reason": "background_commit_in_flight", "ref": owner.name, "side_effect_state": "unknown"}
    cleanup = {"drain_complete": False, "shutdown_mode": "host_drain",
               "background_blockers": [blocked], "unresolved_operation_refs": [],
               "alive_threads": ["background"], "background_session_scan_deferred": True,
               "surviving_background_sessions": None}
    gateway._record_gateway_drain_failure(paths, None, os.getpid(), cleanup, context=context)
    state = io.read_json_file(paths.state)
    proof = io.read_json_file(paths.root / state["drain_proof"]["ref"])
    assert state["status"] == "failed" and state["cleanup_result"]["drain_complete"] is False
    assert proof["process_identity"] == context.process_identity and proof["background_blockers"] == [blocked]
    assert state["side_effect_state"] == proof["side_effect_state"] == "unknown"


def test_ordinary_deploy_route_uses_config_and_same_generation(cli, monkeypatch, owner):
    from agent_py_agent.cli import gateway_stop_command as direct
    from agent_py_agent.cli import parser

    chosen = owner / "agent_config.yaml"
    chosen.write_text("model_backend: echo\n")
    context = Mock(return_value=cli.agent)
    monkeypatch.setattr(direct, "make_lightweight_cli_agent_context", context)
    monkeypatch.setattr(direct, "gateway_paths", lambda _: cli.paths)
    lookup = Mock(return_value=cli.identity["pid"])
    monkeypatch.setattr(direct, "get_running_pid", lookup)
    guard = Mock(return_value=False)
    monkeypatch.setattr(direct, "refuse_stopping_hosting_gateway", guard)
    monkeypatch.setattr(direct, "write_targeted_gateway_stop_request", cli.dispatch)
    monkeypatch.setattr(direct, "wait_for_pid_exit", cli.wait)
    monkeypatch.setattr(direct, "terminate_pid", lambda *_: pytest.fail("signal"))
    monkeypatch.setattr(parser, "build_parser", lambda *_: pytest.fail("loaded full CLI"))
    assert parser.main(["--config", str(chosen), "gateway", "stop", "--timeout", "3", "--kill"]) == 0
    assert str(context.call_args.args[0].config) == str(chosen)
    lookup.assert_called_once_with(cli.paths.pid, cleanup_stale=False)
    guard.assert_called_once_with(cli.identity["pid"])
    assert cli.dispatch.call_args.args == (cli.paths.pid, cli.paths.stop_request)
    assert cli.dispatch.call_args.kwargs["timeout_seconds"] == 3
    assert cli.dispatch.call_args.kwargs["expected_identity"] == cli.identity
    assert cli.dispatch.call_args.kwargs["target_pid"] == cli.identity["pid"]
    assert 0 < cli.dispatch.call_args.kwargs["deadline"] - time.monotonic() <= 15
    cli.wait.assert_called_once_with(cli.identity["pid"], 3)


def test_changed_registration_before_timeout_does_not_receive_term(cli):
    io.write_json_file_atomic(cli.paths.pid, {**cli.identity, "kind": "my-agent-gateway", "start_time": "new"})
    cli.wait.return_value = False
    args = build_parser().parse_args(["gateway", "stop", "--timeout", "3", "--kill"])
    assert gateway.cmd_gateway_stop(args) == 2
    assert io.read_json_file(cli.paths.pid)["start_time"] == "new"
    assert not cli.paths.state.exists()


def test_dispatch_deadline_is_not_success_or_a_reason_to_force(cli):
    cli.dispatch.side_effect = TimeoutError()
    args = build_parser().parse_args(["gateway", "stop", "--timeout", "10"])
    assert gateway.cmd_gateway_stop(args) == 2
    cli.wait.assert_not_called()


def test_stop_projection_carries_lease_but_grants_no_replay(owner):
    paths = gateway_paths_from_root(owner / "gateway")
    paths.root.mkdir()
    identity = {"pid": os.getpid(), "host_id": "fixture", "start_time": "old"}
    context = SimpleNamespace(process_identity=identity, process_started_at=3.0)
    io.write_json_file_atomic(paths.state, {"status": "stopped", "pid": identity["pid"],
                                           "process_identity": identity, "started_at": context.process_started_at})
    leases = [{"lane": owner.name, "curator_lease_id": "original", "curator": True, "resume": True}]
    cleanup = {"pid": identity["pid"], "background_resume_refs": leases, "background_session_scan_deferred": True,
               "surviving_background_sessions": None}
    gateway._record_surviving_background_sessions_state(paths, cleanup, context=context)
    state = io.read_json_file(paths.state)
    assert state["background_resume_refs"] == leases
    assert state["background_session_scan_deferred"] is True and state["surviving_background_sessions"] is None
    assert "handover_allowed" not in state and not io.gateway_lock_writers_drained(paths)
    state["process_identity"] = {**identity, "start_time": "new"}
    io.write_json_file_atomic(paths.state, state)
    gateway._record_surviving_background_sessions_state(paths, {**cleanup, "surviving_background_sessions": 10},
                                                        context=context)
    assert io.read_json_file(paths.state) == state


def test_expired_diagnostic_budget_keeps_in_memory_counts(owner, monkeypatch):
    from agent_py_agent.agent.conversation import decision_reach_counts as counts

    key = str(owner / "decision_reach_counts.json")
    pending = {key: {(1, "probe", "called"): 1}}
    monkeypatch.setattr(counts, "_PENDING", pending)
    monkeypatch.setattr(counts, "_merge_file", lambda *a, **kw: pytest.fail("expired merge"))
    counts.flush_decision_reach_counts(deadline=time.monotonic() - 1)
    assert pending[key] == {(1, "probe", "called"): 1}


@pytest.mark.parametrize("damaged", ["partial", "{}", "", '{"pid":123}'])
def test_unreadable_registration_is_not_an_exit_confirmation(cli, monkeypatch, capsys, damaged):
    monkeypatch.setattr(gateway, "get_running_pid", lambda *a, **kw: None)
    cli.paths.pid.write_text(damaged)
    args = build_parser().parse_args(["gateway", "stop", "--timeout", "3", "--kill"])
    assert gateway.cmd_gateway_stop(args) == 2
    assert "无法确认" in capsys.readouterr().err
    cli.dispatch.assert_not_called()
    cli.wait.assert_not_called()
    assert cli.paths.pid.read_text() == damaged
