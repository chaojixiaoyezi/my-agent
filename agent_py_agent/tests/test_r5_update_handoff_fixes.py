"""更新停机的代次、停放和分页回归：只注入合成进程观察，不启动服务。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_restart_recovery as recovery
from agent_py_agent.agent.conversation import background_shutdown as bg
from agent_py_agent.agent.conversation import runtime, technical_continuation
from agent_py_agent.agent.conversation.claim_execution_binding import ClaimExecutionBinding
from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.gateway_parts import restart_service as rs
from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_db import executor_liveness as executor
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent
from agent_py_agent.cli import gateway_process as gateway
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.cli.models import GatewayRunCleanupRequest


class Clock:
    now = 1000.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        assert 0 <= seconds <= 15
        self.now += seconds
        assert self.now <= 1015


@pytest.fixture
def host(tmp_path, monkeypatch):
    clock = Clock()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    identity = {"pid": 17, "start_time": "12345", "host_id": "fixture"}
    for module in (gateway, handover, rs, bg, executor):
        monkeypatch.setattr(module, "time", clock)
    for module in (gateway, bg, executor):
        monkeypatch.setattr(module, "os", SimpleNamespace(getpid=lambda: 17))
    monkeypatch.setattr(handover, "build_process_identity", lambda pid: dict(identity))
    monkeypatch.setattr(gateway, "get_running_pid", lambda _: None)
    monkeypatch.setattr(gateway, "write_pid_record", lambda *args, **kw: None)
    monkeypatch.setattr(gateway, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(handover, "is_pid_alive", lambda pid: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda observed: False)
    monkeypatch.setattr(recovery, "process_identity_is_live", lambda observed: False)
    monkeypatch.setattr(bg, "process_start_time", lambda pid: identity["start_time"])
    monkeypatch.setattr(executor, "process_start_time", lambda pid: identity["start_time"])
    config = SimpleNamespace(gateway_request_max_attempts=2, gateway_processing_timeout_seconds=1,
                             retention_scan_slice_entries=1, retention_scan_slice_ms=20)
    return SimpleNamespace(clock=clock, paths=paths, process_started_at=1, process_identity=identity,
                           agent=SimpleNamespace(config=config, subagents=SimpleNamespace(workspace=tmp_path)))


def _submit(host, operation="stop_for_update", timeout=2.0):
    return rs.submit_restart_request(
        host.paths, target_pid=17, target_identity=host.process_identity, requester={"kind": "cli"},
        reason="", operation=operation, cooldown_seconds=0, update_timeout_seconds=timeout,
    )["request"]


def _publish(host, request):
    cleanup = {"status": "update_checkpoint", "handover_allowed": True, "predecessor_exit_required": True,
               "checkpoint_count": 0, "checkpoint_digest": refs_digest([])}
    marker = rs.mark_restart_drained(
        host.paths, {**request, "update_resume_refs": []}, old_pid=17, old_process_started_at=1,
        old_process_identity=host.process_identity, active_turns_at_exit=0, cleanup_result=cleanup,
    )
    write_json_file_atomic(host.paths.state, {
        "restart_request_id": request["request_id"], "pid": 17, "started_at": 1,
        "process_identity": host.process_identity, "cleanup_result": cleanup,
    })
    return marker


def test_reused_pid_does_not_mask_checkpoint_or_authorize_unknown_generation(host, monkeypatch):
    marker = _publish(host, _submit(host))
    current = {**host.process_identity}
    monkeypatch.setattr(handover, "is_pid_alive", lambda pid: True)

    def live(identity):
        assert identity == host.process_identity
        return current["start_time"] == identity["start_time"] if current["start_time"] else None

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", live)
    assert handover.take_restart_marker(host.paths) is None
    current["start_time"] = None
    assert handover.take_restart_marker(host.paths) is None
    current["start_time"] = "12346"
    assert handover.take_restart_marker(host.paths) == marker
    assert rs.consume_restart_marker(host.paths, old_pid_alive=lambda pid: True, expected_marker=marker) == marker


@pytest.mark.parametrize("observed, expected", [(False, 0), (None, 2), (True, 2)])
def test_update_wait_uses_the_same_birth_proof_and_deadline(host, monkeypatch, observed, expected):
    def submit(*args, **kwargs):
        result = rs.submit_restart_request(*args, **kwargs)
        _publish(host, result["request"])
        return result

    def live(identity):
        assert identity == host.process_identity
        return observed

    monkeypatch.setattr(handover, "submit_restart_request", submit)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", live)
    monkeypatch.setattr(handover, "is_pid_alive", lambda pid: observed is False)
    result = handover.safe_stop_for_update(host.agent, host.paths, 17, update_deadline=1002.0)
    assert (result, host.clock.now) == (expected, 1000.0 if expected == 0 else 1002.0)


def test_executor_requires_the_original_db_observation_before_reopen(host, tmp_path, monkeypatch):
    path = tmp_path / "runtime.db"
    opened = []

    class Repo:
        def __init__(self, db_path, *, existing_only=False, existing_write_busy_timeout_ms=0):
            self.db_path = db_path
            if existing_only:
                opened.append((db_path, existing_write_busy_timeout_ms))

        @contextmanager
        def transaction(self):
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.row_factory = sqlite3.Row
                yield conn

    repo = Repo(path)
    with repo.transaction() as conn:
        conn.executescript("""
            CREATE TABLE agent_attempts(metadata_json, status, agent_run_id, attempt_id);
            CREATE TABLE agent_runs(run_id, agent_run_id, current_attempt_id);
            INSERT INTO agent_attempts VALUES('{}', 'running', 'agent', 'attempt');
            INSERT INTO agent_runs VALUES('run', 'agent', 'attempt');
        """)
    with executor.attempt_executor(repo, "run", "attempt"):
        with monkeypatch.context() as mp:
            mp.setattr(executor, "runtime_db_identity", lambda _: None, raising=False)
            assert executor.mark_in_process_executors_host_shutdown(deadline=1001) == 0
            assert not opened
        assert executor.mark_in_process_executors_host_shutdown(deadline=1000) == 0
        assert not opened
        assert executor.mark_in_process_executors_host_shutdown(deadline=1001) == 1
        assert opened == [(path, 0)]
        with repo.transaction() as conn:
            row = conn.execute("SELECT metadata_json FROM agent_attempts").fetchone()
            assert json.loads(row[0])["executor"]["host_shutdown"]["marked_at"] == 1000


def test_prebind_freeze_releases_original_scheduler_claim_once(host, monkeypatch):
    control, released = bg.BackgroundShutdown(), []
    signal = SimpleNamespace(reason="scheduled_job_due", thread_id="thread", wake_signal_id="wake")
    claim = SimpleNamespace(run_id="run", claim_id="claim")
    scheduler = SimpleNamespace(store=object(), scheduler_service=SimpleNamespace(
        release=lambda item, **kw: released.append(item)))
    state = SimpleNamespace(stop=False, claim=claim, heartbeat=None, delivery_only=False)
    monkeypatch.setattr(runtime, "_claim_scheduler_wake", lambda *a, **kw: state)
    monkeypatch.setattr(technical_continuation, "recover_user_input_yield", lambda *a: False)

    def interrupt(*args, **kw):
        assert control.checkpoint_for_update(deadline=1001) == []
        control.stop()
        raise bg.BackgroundCommitRefused("thread", "wake")

    monkeypatch.setattr(runtime, "_execute_wake_signal", interrupt)
    with control.observe(None, lane=("owner", "thread")), pytest.raises(bg.BackgroundCommitRefused):
        runtime.BackgroundMainAgentScheduler._run_wake_signal_under_gate(scheduler, signal, now=1000)
    assert released == [claim]


def test_commit_outcome_is_resampled_after_wait_only_for_frozen_candidates(host, monkeypatch, tmp_path):
    from agent_py_agent.agent.agent_core.model import call_runtime

    control = host.background_shutdown = bg.BackgroundShutdown()
    stop = gateway._GatewayHostStop()
    stop.update_deadline = 1002
    stop.planned_handover = True
    request = GatewayRunCleanupRequest(host, 17, stop, None, None, None, None)
    monkeypatch.setattr(call_runtime, "begin_model_call_shutdown", lambda: None)
    monkeypatch.setattr(bg, "interrupt_by_name", lambda _: None)
    monkeypatch.setattr(gateway, "_cancel_active_decisions", lambda _: None)
    monkeypatch.setattr(gateway, "begin_gateway_mcp_drain", lambda: None)
    monkeypatch.setattr(gateway, "_join_gateway_loops", lambda _: [])
    monkeypatch.setattr(gateway, "_join_owner_capacity_maintenance", lambda *_: None)
    monkeypatch.setattr(gateway, "_mark_host_shutdown_executors", lambda **kw: 0)
    monkeypatch.setattr(gateway, "_settle_interrupted_model_calls", lambda: 0)
    monkeypatch.setattr(gateway, "remove_pid_file_if_owned", lambda _: None)
    monkeypatch.setattr(gateway, "remove_gateway_stop_request_if_owned", lambda *a, **kw: None)
    storage = SimpleNamespace(root=tmp_path / "conversations", resolve_compact_root=lambda: tmp_path / "compact")
    with ExitStack() as work, ExitStack() as settling:
        for key, commits in (("settles", settling), ("busy", work)):
            work.enter_context(control.observe(None, lane=("owner", key)))
            item = bg._CURRENT.get()
            claim = ClaimExecutionBinding(SimpleNamespace(storage=storage), key, key, key)
            bg.observe_background_claim(claim, pending_wakes=((key, None),))
            work.callback(item.claims.clear)
            commits.enter_context(bg._register_commit(
                control, item, None, owner=key, watermark=None, curator_closeout=False,
                background_closeout=False, allow_stopping=False,
            ))

        def wait(*, deadline):
            assert deadline == 1002 and len(control._committing) == 2
            settling.close()
            return control.blockers()

        monkeypatch.setattr(control, "wait", wait)
        refs = gateway._cmd_gateway_run_cleanup(request)["update_resume_refs"]
        assert {ref["claim_id"]: ref["commit_unsettled"] for ref in refs} == {"settles": False, "busy": True}
    assert next(ref for ref in refs if ref["claim_id"] == "busy")["commit_unsettled"]


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "synthetic")])
def test_original_conversation_workspace_survives_successor_cwd_change(tmp_path, owner):
    host = home_paths(tmp_path)
    home = home_paths_with_owner(host, resolve_owner_home(host.root, owner))
    before, after = (resolve_runtime_paths_for_agent(SimpleNamespace(), tmp_path / cwd, home)
                     .paths["conversation_workspace"] for cwd in ("before", "after"))
    before.mkdir(parents=True)
    agent = SimpleNamespace(home_paths=home if owner.provider == "local" else host,
                            conversation_store=SimpleNamespace(storage=SimpleNamespace(root=after)))
    ref = {"owner_home": str(home.owner_home_dir), "conversation_root": str(before)}
    scope = recovery._resolve_stores(agent, ref, checkpoint=True)
    assert scope is not None
    original_home, store = scope
    assert original_home.owner_id == home.owner_id and store.storage.root == before
    assert store.storage.resolve_compact_root() == home.owner_compact_dir
    assert not list(before.iterdir())


@pytest.mark.parametrize("operation, timeout", [("stop_for_update", 2.0), ("stop_for_update", None), ("restart", None)])
def test_expired_pending_update_does_not_coalesce_or_block_a_new_operation(host, operation, timeout):
    original = _submit(host)
    host.clock.sleep(1)
    assert _submit(host)["request_id"] == original["request_id"]
    host.clock.sleep(1)
    replacement = _submit(host, operation, timeout)
    assert replacement["request_id"] != original["request_id"]
    assert rs.pending_restart_request(host.paths, pid=17) == replacement
    assert rs.restart_request_remaining(replacement, 2, now=host.clock.time()) == 2
    assert rs.admit_restart_request(host.paths, original, process_identity=host.process_identity,
                                    budget=2) == (None, "restart_request_changed")
    assert rs.pending_restart_request(host.paths, pid=17) == replacement


def test_cleanup_started_cannot_be_superseded_on_expiry(host):
    request = _submit(host)
    admitted, reason = rs.admit_restart_request(host.paths, request, process_identity=host.process_identity,
                                                budget=2, begin_cleanup=True)
    assert not reason and admitted["status"] == "cleanup_started"
    host.clock.sleep(2)
    assert _submit(host, "restart", None) == admitted


@pytest.mark.parametrize("pages, coordinated", [(0, False), (3, True), (0, True), (5, False)])
def test_user_page_budget_is_independent_of_background_pages(host, monkeypatch, pages, coordinated):
    marker = _publish(host, _submit(host))
    users, backgrounds, closed = [], [], []
    scan = SimpleNamespace(more=True, close=lambda: closed.append(1), confirmation_delay=lambda: None)
    if coordinated:
        host.startup_recovery = SimpleNamespace(scan=scan)
    else:
        monkeypatch.setattr(gateway, "ProcessingRecoveryScan", lambda: scan)

    def process(paths, cursor, context, *, limit, slice_ms):
        assert context.planned_restart and cursor is scan and (limit, slice_ms) == (1, 20)
        users.append(1)
        scan.more = len(users) < 3
        return SimpleNamespace(summary={"requeued": 1, "failed": 0}, load_errors=[])

    def recover(agent, selected, *, limit):
        for i in range(pages):
            backgrounds.append(i)
            yield {"rejected": []}

    monkeypatch.setattr(gateway, "recover_gateway_processing_slice", process)
    monkeypatch.setattr(recovery, "recover_update_pages", recover)
    requeued, _ = gateway._cmd_gateway_run_setup(host.agent, host.paths, context=host, restart_marker=marker)
    assert len(backgrounds) == pages
    if coordinated:
        assert requeued == host.startup_recovery.requeued == 1
        assert host.startup_recovery.pending and scan.more
        assert host.startup_recovery.scan is scan and not closed
    else:
        assert requeued == 3 and not scan.more and closed


def test_interrupted_background_recovery_keeps_original_marker_before_generic_scan(host, monkeypatch):
    marker = _publish(host, _submit(host))
    closed = []
    scan = SimpleNamespace(more=True, close=lambda: closed.append(True))
    host.startup_recovery = SimpleNamespace(scan=scan)

    def interrupted(*args, **kwargs):
        yield {"rejected": []}
        raise TimeoutError("fixture unavailable")

    monkeypatch.setattr(gateway, "recover_gateway_processing_slice", lambda *a, **kw: SimpleNamespace(
        summary={"requeued": 1, "failed": 0}, load_errors=[]))
    monkeypatch.setattr(recovery, "recover_update_pages", interrupted)
    monkeypatch.setattr(gateway, "_recover_gateway_stale_attempts", lambda _: pytest.fail("premature recovery"))
    with pytest.raises(TimeoutError, match="fixture unavailable"):
        gateway._cmd_gateway_run_setup(host.agent, host.paths, context=host, restart_marker=marker)
    assert closed and handover.take_restart_marker(host.paths) == marker


@pytest.mark.parametrize("deferred", [False, True])
def test_stalled_standalone_recovery_yields_then_preserves_marker(host, monkeypatch, deferred):
    marker = _publish(host, _submit(host))
    host.agent.config.gateway_ready_timeout_seconds = 1
    scan = SimpleNamespace(more=True, close=lambda: None, confirmation_delay=lambda: 0.25 if deferred else None)
    seen = []

    def busy(*a, **kw):
        seen.append(host.clock.now)
        return SimpleNamespace(summary={"checked": 1, "requeued": 0, "failed": 0}, load_errors=[])

    monkeypatch.setattr(gateway, "ProcessingRecoveryScan", lambda: scan)
    monkeypatch.setattr(gateway, "recover_gateway_processing_slice", busy)
    monkeypatch.setattr(gateway, "_recover_gateway_stale_attempts", lambda _: pytest.fail("premature recovery"))
    with pytest.raises(TimeoutError):
        gateway._cmd_gateway_run_setup(host.agent, host.paths, context=host, restart_marker=marker)
    assert host.clock.now == pytest.approx(1001)
    assert len(seen) == 4 if deferred else 1 < len(seen) <= 103
    assert handover.take_restart_marker(host.paths) == marker
