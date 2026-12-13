"""Offline update: only synthetic in-process work, time, process observations and signals."""
from __future__ import annotations

import argparse
import os
import time
from collections import Counter
from contextlib import ExitStack, nullcontext
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_restart_recovery as recovery
from agent_py_agent.agent.conversation import background_shutdown as bg
from agent_py_agent.agent.conversation.claim_execution_binding import ClaimExecutionBinding
from agent_py_agent.agent.gateway_parts import daemon_metadata, request_execution
from agent_py_agent.agent.gateway_parts import restart_service as rs
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli import gateway_process as gateway
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.cli.models import GatewayRunCleanupRequest


class Clock:
    def __init__(self):
        self.started = self.now = time.monotonic()
        self.wall = time.time()

    def monotonic(self):
        return self.now

    def time(self):
        return self.wall + self.now - self.started

    def sleep(self, seconds):
        assert 0 <= seconds <= 15
        self.now += seconds


@pytest.fixture
def host(tmp_path, monkeypatch):
    rs.reset_restart_drain_state()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    gateway._ensure_recovery_dirs(paths)
    identity = {"pid": os.getpid(), "start_time": "12345", "host_id": "synthetic"}
    write_json_file_atomic(paths.state, {"pid": identity["pid"], "process_identity": identity, "started_at": 1.0})
    agent = SimpleNamespace(config=AgentConfig(), home_paths=SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(handover, "build_process_identity", lambda pid: identity)
    monkeypatch.setattr(bg, "process_start_time", lambda pid: "12345")
    monkeypatch.setattr(recovery, "process_identity_is_live", lambda identity: False)
    monkeypatch.setattr(gateway, "make_lightweight_cli_agent_context", lambda *a, **kw: agent)
    monkeypatch.setattr(gateway, "gateway_paths", lambda a: paths)
    monkeypatch.setattr(gateway, "get_running_pid", lambda *a, **kw: identity["pid"])
    monkeypatch.setattr(gateway, "refuse_stopping_hosting_gateway", lambda _: False)
    monkeypatch.setattr(gateway, "_background_processes_for_stop", lambda a: pytest.fail("serial process scan"))
    monkeypatch.setattr(gateway, "_force_kill_gateway", lambda *a: pytest.fail("must not force"))
    monkeypatch.setattr(gateway, "write_targeted_gateway_stop_request", lambda *a, **kw: pytest.fail("ordinary stop"))
    monkeypatch.setattr(gateway, "is_pid_alive", lambda pid: False)
    try:
        yield SimpleNamespace(paths=paths, agent=agent, process_started_at=1.0, process_identity=identity,
                              background_shutdown=bg.BackgroundShutdown())
    finally:
        rs.reset_restart_drain_state()


def _args(timeout=None, **other):
    return SimpleNamespace(update=True, timeout=timeout, reason="", **other)


def _add_turns(host):
    owners = [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_test")]
    for i in range(20):
        key = f"gwreq-test-{i}"
        write_json_file_atomic(host.paths.processing / f"{key}.json", {
            "id": key, "kind": "ask", "status": "processing", "turn_phase": "open", "attempts": 1,
            "execution_attempt_id": f"attempt-{i}", "lease_started_at": time.time() - 100,
            REQUEST_OWNER_KEY: asdict(owners[i % 2]),
        })


def _observe_runs(control, stack, root, count=200):
    for i in range(count):
        owner = "main" if i % 2 == 0 else "ou_test"
        home = root / owner
        thread = f"thread-{i}"
        stack.enter_context(control.observe(None, lane=(owner, thread)))
        storage = SimpleNamespace(root=home / "conversations", resolve_compact_root=lambda home=home: home / "compact")
        claims = SimpleNamespace(storage=storage, load=lambda *a, **kw: {})
        claim = ClaimExecutionBinding(claims, thread, f"claim-{i}", thread)
        scheduler = SimpleNamespace(run_id=f"run-{i}", claim_id=f"claim_1_{i}",
                                    run={"job_id": f"job-{i}", "claim_epoch": 1})
        bg.observe_background_claim(claim, pending_wakes=((f"wake-{i}", None),), scheduler_claim=(scheduler, None))


def _stop(host, clock, monkeypatch, signals, commits):
    control = host.background_shutdown
    stop = gateway._GatewayHostStop()
    loop = SimpleNamespace(ident=1, join=lambda timeout: clock.sleep(timeout), is_alive=lambda: True)
    request = GatewayRunCleanupRequest(host, os.getpid(), stop, loop, loop, loop, None)
    from agent_py_agent.agent.agent_core.model import call_runtime

    model_sealed = []
    monkeypatch.setattr(call_runtime, "begin_model_call_shutdown", lambda: model_sealed.append(True))
    monkeypatch.setattr(bg, "interrupt_by_name", signals.append)
    monkeypatch.setattr(handover.admission, "snapshot", lambda: {"total": 20})
    monkeypatch.setattr(gateway, "_record_surviving_background_sessions", lambda *_: pytest.fail("session scan"))
    monkeypatch.setattr(gateway, "_mark_host_shutdown_executors", lambda **kw: 0)
    monkeypatch.setattr(gateway, "_flush_decision_reach_counts", lambda: None)
    monkeypatch.setattr(gateway, "_write_gateway_heartbeat", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "remove_pid_file_if_owned", lambda *_: None)
    monkeypatch.setattr(gateway, "remove_gateway_stop_request_if_owned", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_join_owner_capacity_maintenance", lambda *a: None)
    monkeypatch.setattr(gateway, "_settle_interrupted_model_calls", lambda: 0)
    monkeypatch.setattr(gateway, "begin_gateway_mcp_drain", lambda: lambda timeout: clock.sleep(timeout) or 0)

    def cancel(_request):
        assert stop.is_set() and len(set(signals)) == 200
        assert control.stopping and rs.restart_draining() and model_sealed == [True]
        # Previously admitted writes can finish once. No new write enters after the freeze.
        commits.close()
        clock.sleep(gateway._gateway_cleanup_wait(request, 2))

    monkeypatch.setattr(gateway, "_cancel_active_decisions", cancel)
    report = handover.drain_for_requested_restart(host, host.process_identity)
    assert report and report["restart"]["operation"] == "stop_for_update"
    stop.planned_handover = True
    stop.update_deadline = report["update_deadline"]
    cleanup = gateway._cmd_gateway_run_cleanup(request)
    result = handover.finalize_restart_cleanup(host, report["restart"], cleanup,
        proof_deadline=report["final_proof_deadline"], publish_deadline=report["restart_publish_deadline"])
    assert result["handover_allowed"] and result["status"] == "update_checkpoint"
    assert not result["drain_complete"] and result["predecessor_exit_required"]
    return False


def _verify_resumed_turns(host):
    notices = Counter()
    resets = []
    writer = SimpleNamespace(write_turn_resumed=lambda cause, **kw: resets.append((cause, kw)))
    for i in range(20):
        key = f"gwreq-test-{i}"
        row = read_json_file(host.paths.inbox / f"{key}.json")
        assert row["status"] == "pending" and row["active_turn_recovery"]["unplanned_resume_count"] == 0
        assert not (host.paths.processing / f"{key}.json").exists()
        request_execution._publish_gateway_turn_resumed(writer, row, key)
        if request_execution._turn_resumed_host_notice(row, key):
            notices[row[REQUEST_OWNER_KEY]["provider"]] += 1
    assert notices == {"feishu": 1, "local": 1} and len(resets) == 20
    assert sum(not kw.get("silent") for _, kw in resets) == 2


def _install_memory_stores(host, effects, monkeypatch):
    """Keep scheduler epoch/queue CAS real; substitute only its storage and I/O fixtures."""
    from agent_py_agent.agent.scheduler import repository as sched

    rows, wakes, ledger = {}, {}, {"runs": {}}
    for i in range(200):
        thread, run, wake = f"thread-{i}", f"run-{i}", f"wake-{i}"
        rows[thread] = {"schema_version": "background_run_claim.v1", "thread_id": thread,
                        "claim_scope_id": thread, "claim_id": f"claim-{i}", "task_id": run,
                        "owner_process": host.process_identity, "status": "running"}
        wakes[wake] = SimpleNamespace(
            wake_signal_id=wake, thread_id=thread, root_task_id=run, reason="scheduled_job_due",
            status="pending", handled_at=0, metadata={"scheduler_run_id": run, "scheduler_job_id": f"job-{i}"},
        )
        ledger["runs"][run] = {
            "run_id": run, "claim_id": f"claim_1_{i}", "claim_epoch": 1, "job_id": f"job-{i}",
            "thread_id": thread, "wake_signal_id": wake, "status": "claimed",
            "runner_pid": host.process_identity["pid"], "runner_start_time": "12345",
        }

    class MemoryScheduler:
        recover_background_restart_run = sched.SchedulerRepository.recover_background_restart_run

        def _mutation_scope(self, **kwargs):
            return nullcontext((ledger, None))

        def _parse_run(self, raw):
            self.current = raw["run_id"]
            return raw, None

        def _restart_handoff_run_safe(self, store, run):
            return not run.get("pending_effects")

        def _write_store_unlocked(self, store, admission):
            # No fixture deduplication: a second write counts twice.
            effects.update([self.current])

    home = SimpleNamespace(owner_scheduler_dir=host.paths.root)
    store = SimpleNamespace(
        wakes=SimpleNamespace(pending_one=lambda key, **kw: wakes[key]),
        claims=SimpleNamespace(load_report=lambda thread, **kw: (rows[thread], None),
                               finish=lambda payload: rows[payload["thread_id"]].update(status="cancelled")),
    )
    monkeypatch.setattr(sched, "_runner_liveness", lambda _: "dead")
    monkeypatch.setattr(recovery, "_resolve_stores", lambda agent, candidate, *, checkpoint: (home, store))
    monkeypatch.setattr(recovery, "_scheduler_repo", lambda agent, home: MemoryScheduler())
    return ledger


def test_bounded_update_20_turns_200_scheduled_and_pending_commits(host, monkeypatch):
    _add_turns(host)
    control = host.background_shutdown
    signals, effects = [], Counter()
    with ExitStack() as slices, ExitStack() as commits, monkeypatch.context() as mp:
        _observe_runs(control, slices, host.agent.home_paths.root)
        for i in range(3):
            commits.enter_context(bg._register_commit(
                control, None, None, owner=f"commit-{i}", watermark=None, curator_closeout=False,
                background_closeout=False, allow_stopping=False,
            ))
            commits.callback(effects.update, [f"commit-{i}"])
        clock = Clock()
        for module in (bg, gateway, handover, rs):
            mp.setattr(module, "time", clock)
        mp.setattr(daemon_metadata, "process_identity_is_live", lambda identity: _stop(host, clock, mp, signals, commits))
        assert gateway.cmd_gateway_stop(_args()) == 0
        assert clock.now - clock.started == pytest.approx(6)
        assert clock.now - clock.started <= 15
        assert len(set(signals)) == 200
        assert effects == {f"commit-{i}": 1 for i in range(3)}
        # Fake worker teardown does not own a durable billing/claim store.
        for item in control.slices:
            item.claims.clear()
    rs.reset_restart_drain_state()
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda identity: False)
    marker = handover.take_restart_marker(host.paths)
    assert marker and rs.restart_completed_path(host.paths).exists()
    with monkeypatch.context() as mp:
        mp.setattr(daemon_metadata, "process_identity_is_live", lambda identity: True)
        assert rs.consume_restart_marker(host.paths, old_pid_alive=lambda pid: True) is None
    assert rs.consume_restart_marker(host.paths, old_pid_alive=lambda pid: False,
                                     now=marker["drained_at"] + 3600, consume=False) == marker
    ledger = _install_memory_stores(host, effects, monkeypatch)
    # Checkpoint and lineage validation are tested before the original CAS path.
    changed = {**marker, "update_resume_refs": marker["update_resume_refs"][:-1]}
    assert not rs.update_checkpoint_ready(changed)
    assert not rs.update_checkpoint_ready({**marker, "old_pid": 2**30})
    with pytest.raises(RuntimeError):
        list(recovery.recover_update_pages(host.agent, changed, limit=8))
    assert sum(effects.values()) == 3
    # First consume interrupted after a page: predecessor proof and canonical run ids stay unchanged.
    page = next(recovery.recover_update_pages(host.agent, marker, limit=13))
    assert len(page["recovered"]) == 13
    pages = list(recovery.recover_update_pages(host.agent, marker, limit=13))
    assert len(pages) == 16 and max(len(p["recovered"]) for p in pages) == 13
    assert all(row["status"] == "queued" and not row["claim_id"] for row in ledger["runs"].values())
    assert sum(effects.values()) == 203 and set(effects.values()) == {1}
    # The real startup coordinator consumes the marker only after all pages. No
    # service loop, child process, real PID publication, HTTP or model is started.
    host.agent.config = SimpleNamespace(gateway_request_max_attempts=2, gateway_processing_timeout_seconds=1,
                                        retention_scan_slice_entries=4, retention_scan_slice_ms=500)
    host.agent.subagents = SimpleNamespace(workspace=host.paths.root)
    monkeypatch.setattr(gateway, "write_pid_record", lambda *a, **kw: None)
    requeued, _ = gateway._cmd_gateway_run_setup(host.agent, host.paths, context=host, restart_marker=marker)
    assert requeued == 20
    _verify_resumed_turns(host)
    assert sum(effects.values()) == 203 and set(effects.values()) == {1}
    assert rs.consume_restart_marker(host.paths, old_pid_alive=lambda pid: False) is None
    assert not rs.restart_completed_path(host.paths).exists()


def test_timeout_shared_even_after_marker_no_second_grace(host, monkeypatch):
    clock = Clock()
    for module in (gateway, handover, rs):
        monkeypatch.setattr(module, "time", clock)
    strict = {}

    def alive(identity):
        if not strict:
            strict.update(rs.submit_restart_request(
                host.paths, target_pid=identity["pid"], requester={"kind": "cli"}, reason="",
                cooldown_seconds=0, operation="stop_for_update", config=host.agent.config,
            ))
        return True

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", alive)
    assert gateway.cmd_gateway_stop(_args(2.75)) == 2
    assert clock.now - clock.started == pytest.approx(2.75)
    request = rs.pending_restart_request(host.paths, pid=os.getpid())
    assert request and rs.restart_request_remaining(request, 15, now=clock.time()) == pytest.approx(0)
    assert strict["status"] == "conflict"


def test_no_sequential_controller_timeouts(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(gateway_loops, "time", clock)
    child = SimpleNamespace(join=lambda timeout: clock.sleep(timeout))
    supervisor = SimpleNamespace(shutdown=lambda: None, _shutdown_control=SimpleNamespace(update_deadline=clock.now + 10))
    gateway_loops._shutdown_background_main(supervisor, (child,) * 4)
    assert clock.now - clock.started == pytest.approx(2)


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeout_never_arms_update(host, timeout):
    assert gateway.cmd_gateway_stop(_args(timeout)) == 2
    assert not rs.restart_request_path(host.paths).exists()


@pytest.mark.parametrize("remote", [False, True])
def test_real_synthetic_ledger_reclaims_only_original_epoch(tmp_path, monkeypatch, remote):
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
    from agent_py_agent.agent.scheduler import repository as sched
    from agent_py_agent.agent.scheduler.service import SchedulerService
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import (
        home_paths_with_owner,
        resolve_owner_home,
    )
    from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent

    host = home_paths(tmp_path)
    owner = OwnerIdentity.provider_user("feishu", "ou_test") if remote else OwnerIdentity.local_main()
    home = home_paths_with_owner(host, resolve_owner_home(host.root, owner))
    paths = resolve_runtime_paths_for_agent(SimpleNamespace(), home.owner_home_dir, home).paths
    store = ConversationStore(paths["conversation_workspace"], compact_root=home.owner_compact_dir)
    repo = sched.SchedulerRepository(home.owner_scheduler_dir, owner_provider=home.owner_provider,
                                    owner_kind=home.owner_kind, owner_id=home.owner_id)
    agent = SimpleNamespace(home_paths=host if remote else home, conversation_store=store, scheduler_repository=repo)
    thread = store.threads.create(canonical_user_id=home.owner_id).thread_id
    repo.create_job(sched.SchedulerJobCreateRequest(
        name="synthetic", prompt="offline", thread_id=thread,
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"}, now=900,
    ))
    service = SchedulerService(repo, conversation_store=store)
    wake_id, = service.enqueue_ready_runs(now=1000)
    wake = store.wakes.pending_one(wake_id)
    original = service.claim_wake(wake, now=1001).claim
    row = store.claims.acquire({"thread_id": thread, "task_id": original.run_id})
    claim = ClaimExecutionBinding(store.claims, thread, row["claim_id"], thread)
    control = bg.BackgroundShutdown()
    identity = build_process_identity()
    with control.observe(None, lane=(home.owner_id, thread)):
        bg.observe_background_claim(claim, pending_wakes=((wake_id, store.wakes.pending_one),),
                                    scheduler_claim=(original, repo.restart_handoff_run))
        refs = control.checkpoint_for_update(deadline=time.monotonic() + 2)
        ref, = refs
    # Only the same-process fixture is made dead; no live process is signalled or tested.
    monkeypatch.setattr(sched, "_runner_liveness", lambda _: "dead")
    assert recovery._recover_update_ref(agent, {**ref, "commit_unsettled": True}, identity,
                                        "test-update") == "background_commit_outcome_unconfirmed"
    wrong = {**ref, "scheduler_claim": {**ref["scheduler_claim"], "claim_epoch": 99}}
    assert recovery._recover_update_ref(agent, wrong, identity, "test-update")
    assert repo.get_active_run(original.run_id)["status"] == "claimed"
    assert recovery._recover_update_ref(agent, ref, identity, "test-update") == ""
    assert recovery._recover_update_ref(agent, ref, identity, "test-update") == ""
    assert repo.get_active_run(original.run_id)["status"] == "queued"
    successor = service.claim_wake(wake, now=1002).claim
    assert successor.run["claim_epoch"] == original.run["claim_epoch"] + 1
    assert recovery._recover_update_ref(agent, ref, identity, "test-update")
    assert repo.get_active_run(original.run_id)["claim_id"] == successor.claim_id



def test_no_second_grace_when_final_checkpoint_arrives_just_before_deadline(host, monkeypatch):
    from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest

    clock = Clock()
    for module in (gateway, handover, rs):
        monkeypatch.setattr(module, "time", clock)

    def alive(identity):
        pid = identity["pid"]
        if not rs.restart_completed_path(host.paths).exists():
            request = rs.pending_restart_request(host.paths, pid=pid)
            clock.sleep(2.5)
            marker = rs.mark_restart_drained(
                host.paths, {**request, "update_resume_refs": []}, old_pid=pid, old_process_started_at=1,
                old_process_identity=host.process_identity, active_turns_at_exit=0,
                cleanup_result={"status": "update_checkpoint", "handover_allowed": True,
                                "predecessor_exit_required": True, "checkpoint_count": 0,
                                "checkpoint_digest": refs_digest([])},
            )
            assert rs.update_checkpoint_ready(marker)
        return True

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", alive)
    assert gateway.cmd_gateway_stop(_args(2.75)) == 2
    assert clock.now - clock.started == pytest.approx(2.75)


def test_budget_and_policy_are_bound_to_same_generation(host):
    from agent_py_agent.cli.subcommands_gateway import _add_gateway_start_stop_subcommands

    parser = argparse.ArgumentParser()
    _add_gateway_start_stop_subcommands(parser.add_subparsers())
    args = parser.parse_args(["stop", "--update", "--timeout", "4"])
    assert args.update and not args.drain and args.timeout == 4.0
    assert gateway.cmd_gateway_stop(_args(drain=True)) == 2
    assert gateway.cmd_gateway_stop(_args(kill=True)) == 2
    pid = host.process_identity["pid"]
    rs.submit_restart_request(host.paths, target_pid=pid, target_identity=host.process_identity,
                              operation="stop_for_update", update_timeout_seconds=4.0,
                              requester={"kind": "cli"}, reason="", cooldown_seconds=0, config=host.agent.config)
    original = rs.pending_restart_request(host.paths, pid=pid)
    assert original["restart_receipt"]["budgets"]["handover_seconds"] == 4
    for invalid in ({"restart_receipt": {}}, {"update_policy": "unknown"}, {"target_process_identity": None}):
        write_json_file_atomic(rs.restart_request_path(host.paths), {**original, **invalid})
        assert rs.pending_restart_request(host.paths, pid=pid) is None
        assert handover.drain_for_requested_restart(host, host.process_identity) is None
        assert not rs.restart_draining()


def test_silent_tui_still_resets_turn_and_closes_tools():
    from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
    from agent_py_agent.cli.chat_parts.tui_runtime import _close_resumed_turn_generation

    output, chunks, closed = [], [], []

    def end(**kw):
        closed.append(kw["phase"])

    writer = SimpleNamespace(flush=lambda: None, _write_event=chunks.append)
    adapter = SimpleNamespace(
        _lock=nullcontext(), _finished=False, request_id="r", _public_text_call="", _resume_generation=0,
        _permissions=SimpleNamespace(cancel_pending=lambda: closed.append("cancelled")),
        _tool_input_projector={}, _close_compact_if_active=end, _complete_thinking=end,
        _complete_active_assistant=end, _open_tool_blocks={"old-tool"},
        _publish=lambda kind, *a, **kw: output.append(kind),
    )
    BufferedChunkStreamWriter.write_turn_resumed(writer, "gateway_safe_restart", silent=True)
    assert _close_resumed_turn_generation(adapter, chunks[-1])
    assert output == ["tool_failed"] and closed == ["cancelled", "interrupted", "interrupted", "interrupted"]
    assert adapter._resume_generation == 1
    BufferedChunkStreamWriter.write_turn_resumed(writer, "gateway_restart")
    assert _close_resumed_turn_generation(adapter, chunks[-1])
    assert output == ["tool_failed", "system_message"] and adapter._resume_generation == 2


def test_executor_marker_reopens_existing_sqlite_with_no_busy_wait(tmp_path, monkeypatch):
    import json

    from agent_py_agent.agent.runtime_db import executor_liveness as executor
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    repo = RuntimeRepository(runtime_db_path(tmp_path))
    task = repo.create_task(owner_id="local/main")
    run = repo.create_task_run(task_id=task["task_id"])
    worker = repo.create_agent_run(task_run_id=run["task_run_id"], run_id="run-test")
    attempt = repo.create_attempt(worker["agent_run_id"])["attempt_id"]
    connections = []
    connect = RuntimeRepository._runtime_connect

    def observe_open(instance):
        assert instance is not repo and instance.existing_only and instance.db_path == repo.db_path
        conn = connect(instance)
        connections.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return conn

    with executor.attempt_executor(repo, "run-test", attempt):
        with monkeypatch.context() as mp:
            mp.setattr(RuntimeRepository, "_runtime_connect", observe_open)
            assert executor.mark_in_process_executors_host_shutdown(deadline=time.monotonic() - 1) == 0
            assert not connections
            assert executor.mark_in_process_executors_host_shutdown(deadline=time.monotonic() + 2) == 1
        assert connections == [0]
        metadata = json.loads(repo.get_attempt(attempt)["metadata_json"])
        assert metadata["executor"]["host_shutdown"]["pid"] == os.getpid()
        assert metadata["executor"]["status"] == "running"
