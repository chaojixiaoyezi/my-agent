"""只用合成进程身份和虚拟时间，区分普通排空与显式更新停机。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_restart_recovery as recovery
from agent_py_agent.agent.conversation import background_shutdown as bg
from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.gateway_parts import restart_service as rs
from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.tests._restart_marker import consume_for_generation


class Clock:
    now = 1000.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        assert 0 <= seconds <= 3
        self.now += seconds
        assert self.now <= 1015


@pytest.fixture
def host(tmp_path, monkeypatch):
    clock = Clock()
    identity = {"host_id": "fixture", "pid": 17, "start_time": "birth"}
    for module in (rs, handover, gateway_loops, bg):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(bg, "os", SimpleNamespace(getpid=lambda: 17))
    monkeypatch.setattr(bg, "process_start_time", lambda pid: "birth")
    monkeypatch.setattr(handover, "build_process_identity", lambda pid: dict(identity))
    monkeypatch.setattr(handover, "is_pid_alive", lambda pid: pytest.fail("PID-only observation"))
    monkeypatch.setattr(handover, "append_restart_cancellation", lambda *a, **kw: {"notification_results": []})
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda value: pytest.fail("unexpected observation"))
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    write_json_file_atomic(paths.state, {"pid": 17, "process_identity": identity, "started_at": 1.0})
    config = SimpleNamespace(gateway_restart_handover_timeout_seconds=2.0)
    return SimpleNamespace(paths=paths, clock=clock, process_identity=identity, agent=SimpleNamespace(config=config))


def submit(host, operation, timeout=None):
    return rs.submit_restart_request(
        host.paths, operation=operation, target_pid=17, target_identity=host.process_identity, reason="",
        config=host.agent.config, requester={"kind": "cli"}, cooldown_seconds=0, update_timeout_seconds=timeout,
    )


@pytest.mark.parametrize("operation", ["restart", "stop_for_update"])
def test_legacy_pending_retains_its_receipt_until_admission_or_cancellation(host, operation):
    original = submit(host, operation)["request"]
    host.clock.sleep(2)
    other = "restart" if operation == "stop_for_update" else "stop_for_update"
    assert submit(host, other)["status"] == "conflict"
    assert submit(host, "stop_for_update", 1)["status"] == "conflict"
    again = submit(host, operation)
    assert again["status"] == "coalesced" and again["request"] == original
    assert rs.restart_request_remaining(original, 2, now=host.clock.time()) == 0


def test_expired_checkpoint_can_still_be_replaced(host):
    original = submit(host, "stop_for_update", 1)["request"]
    host.clock.sleep(1)
    replacement = submit(host, "restart")
    assert replacement["status"] == "scheduled" and replacement["request"]["request_id"] != original["request_id"]
    assert rs.admit_restart_request(host.paths, original, process_identity=host.process_identity,
                                    budget=1) == (None, "restart_request_changed")


@pytest.mark.parametrize("mode, budget, waits", [
    ("ordinary", None, [2, 2, 2]), ("restart", 1, [2, 2, 2]),
    ("update", 1, [1, 0, 0]), ("update", 10, [2, 0, 0]),
])
def test_only_update_shares_one_controller_join_deadline(host, mode, budget, waits):
    control = bg.BackgroundShutdown()
    if mode == "restart":
        assert not control.pause_for_restart(deadline=host.clock.time() + budget)
    if mode == "update":
        assert not control.checkpoint_for_update(deadline=host.clock.time() + budget)
    observed = []

    def join(timeout):
        observed.append(timeout)
        host.clock.sleep(timeout)

    supervisor = SimpleNamespace(shutdown=control.stop, _shutdown_control=control)
    gateway_loops._shutdown_background_main(supervisor, (SimpleNamespace(join=join),) * 3)
    assert observed == waits


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "synthetic")])
def test_original_workspace_reopen_policy_for_each_layout(tmp_path, owner, monkeypatch):
    host = home_paths(tmp_path)
    home = home_paths_with_owner(host, resolve_owner_home(host.root, owner))
    before, after = (resolve_runtime_paths_for_agent(SimpleNamespace(), tmp_path / cwd, home)
                     .paths["conversation_workspace"] for cwd in ("before", "after"))
    before.mkdir(parents=True)
    agent = SimpleNamespace(home_paths=home if owner.provider == "local" else host,
                            conversation_store=SimpleNamespace(storage=SimpleNamespace(root=after)))
    ref = {"owner_home": str(home.owner_home_dir), "conversation_root": str(before),
           "claim_id": "claim", "thread_id": "thread", "pending_wake": "wake", "commit_unsettled": False}
    opened = []

    def store(root, *, initialize, compact_root):
        assert not initialize and root == before and compact_root == home.owner_compact_dir
        opened.append(root)
        return SimpleNamespace(wakes=SimpleNamespace(pending_one=lambda *a, **kw: None))

    monkeypatch.setattr(recovery, "ConversationStore", store)
    identity = {"host_id": "fixture", "pid": 17, "start_time": "birth"}
    assert recovery._recover_update_ref(agent, ref, identity, "update") == "background_wake_not_pending"
    assert opened == [before]
    opened.clear()
    legacy = recovery._recover_ref(agent, ref, 17, "ordinary")
    if owner.provider == "local":
        assert legacy == "background_owner_scope_changed" and not opened
    else:
        assert legacy == "background_wake_not_pending" and opened == [before]


@pytest.mark.parametrize("checkpoint, outcome, duration, expected", [
    (False, "exit", 2.5, 0), (False, "unknown", 3.75, 2), (False, "cancel", 1.0, 2),
    (True, "exit", 2, 2), (True, "unknown", 2, 2),
])
def test_offline_stop_exit_grace_and_cancellation(host, monkeypatch, checkpoint, outcome, duration, expected):
    start = host.clock.now

    def observe(identity):
        assert identity == host.process_identity
        elapsed = host.clock.now - start
        if elapsed == (0.75 if outcome == "cancel" else 1.75):
            request = rs.pending_restart_request(host.paths, pid=17)
            assert rs.update_checkpoint_requested(request) is checkpoint
            if outcome == "cancel":
                write_json_file_atomic(host.paths.state, {"restart_drain": {
                    "request_id": request["request_id"], "phase": "cancelled", "reason": "drain_timeout",
                }})
            else:
                cleanup = {"status": "clean_drain", "handover_allowed": True}
                if checkpoint:
                    cleanup.update(status="update_checkpoint", predecessor_exit_required=True,
                                   checkpoint_count=0, checkpoint_digest=refs_digest([]))
                    request = {**request, "update_resume_refs": []}
                rs.mark_restart_drained(host.paths, request, old_pid=17, old_process_started_at=1,
                                        old_process_identity=identity, active_turns_at_exit=0, cleanup_result=cleanup)
        return None if outcome == "unknown" else elapsed < 2.5

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", observe)
    options = {"update_deadline": start + 2} if checkpoint else {}
    assert handover.safe_stop_for_update(host.agent, host.paths, 17, **options) == expected
    assert host.clock.now - start == duration


@pytest.mark.parametrize("case, status", [
    ("parked", "clean_drain"), ("model", "safe_model_handoff"), ("forced", "forced_after_drain_timeout"),
    ("background", "incomplete"), ("error", "incomplete"), ("alive", "incomplete"),
])
def test_ordinary_handover_waits_for_exact_exit_without_overriding_vetoes(host, monkeypatch, case, status):
    request = submit(host, "restart")["request"]
    parked = {"reason": "foreground_turn_unsettled", "ref": "gateway_admission", "count": 1}
    model = {"reason": "bounded_call_retained", "ref": "model", "purpose": "model"}
    blocked = {"reason": "background_operation_unsettled", "ref": "claim"}
    marker = rs.mark_restart_drained(
        host.paths, {**request, "restart_mode": "fast" if case in {"model", "forced"} else "graceful"},
        old_pid=17, old_process_started_at=1, old_process_identity=host.process_identity, active_turns_at_exit=1,
        forced_after_drain_timeout=case == "forced", executing_tools=[], cleanup_result={"status": "pending"},
    )
    cleanup = {"drain_complete": False, "unresolved_operation_refs": [parked],
               "background_blockers": [model] if case == "model" else [blocked] if case in {"background", "forced"} else [],
               "alive_threads": ["fixture"] if case == "alive" else [], "cleanup_error": "fixture" if case == "error" else ""}
    result = handover.finalize_restart_cleanup(host, marker, cleanup)
    assert result["status"] == status and result["handover_allowed"] is (status != "incomplete")
    assert result["continuation_refs"] == ([parked, model] if case == "model" else [parked])

    def observe(identity):
        assert identity == host.process_identity
        return live

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", observe)
    for live in (True, None):
        assert handover.take_restart_marker(host.paths) is None
        assert rs.restart_completed_path(host.paths).exists()
    live = False
    successor = handover.take_restart_marker(host.paths)
    if status == "incomplete":
        assert successor is None
    else:
        assert successor["cleanup_result"]["status"] == status
        assert not rs.restart_completed_path(host.paths).exists()


@pytest.mark.parametrize("operation", ["restart", "stop_for_update"])
def test_pending_wake_needs_final_approval_and_original_exit(host, monkeypatch, operation):
    request = submit(host, operation)["request"]
    refs = [{"resume": True, "pending_wake": "wake", "lane": "lane"}]

    def verify(items, *, deadline):
        assert items == refs
        return []

    host.background_shutdown = SimpleNamespace(verify_restart_resume=verify)
    marker = rs.mark_restart_drained(
        host.paths, {**request, "background_resume_refs": refs}, old_pid=17, old_process_started_at=1,
        old_process_identity=host.process_identity, active_turns_at_exit=1, cleanup_result={"status": "pending"},
    )
    assert consume_for_generation(monkeypatch, host, alive=False) is None
    result = handover.finalize_restart_cleanup(host, marker, {
        "drain_complete": False, "background_blockers": [{"reason": "background_slice_running", "ref": "lane"}],
    })
    assert result["status"] == "safe_background_handoff"
    assert consume_for_generation(monkeypatch, host, alive=True) is None
    assert consume_for_generation(monkeypatch, host, alive=None) is None
    assert consume_for_generation(monkeypatch, host, alive=False)["background_resume_refs"] == refs
