"""Frozen gateway_restart.completed v1 from both pre-upgrade Gateway writers; no OS process probes."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_restart_recovery
from agent_py_agent.agent.gateway_parts import (
    daemon_metadata,
    recovery,
    request_ready_index,
    request_worker,
    runtime_file_retention,
)
from agent_py_agent.agent.gateway_parts import restart_service as service
from agent_py_agent.agent.gateway_parts.inbox_fairness import GatewayInboxPolicy
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    REQUEST_OWNER_KEY,
    frozen_request_owner,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli import gateway_process, gateway_restart_handover

# Both revisions have identical writer bodies. Exercise two real field types with synthetic values.
_RELEASES = [
    pytest.param(17001, id="155d6e71a514093a82a6c9c988487b53176a606f"),
    pytest.param("Thu Jan  1 00:00:01 1970", id="d4d923dc36dd74e5dbfdc743e32b01eca9ca864f"),
]
_OWNERS = [pytest.param(OwnerIdentity.local_main(), id="local-main"),
           pytest.param(OwnerIdentity.provider_user("feishu", "fixture"), id="feishu-user")]
_PHASES = ("import", "config", "db_open", "index_warm", "mcp_spawn", "listener_ready",
           "epoch_transfer", "request_continuation")


def _published(identity, owner_id, case):
    """Freeze old submit → mark_restart_drained → final cleanup CAS, never call today's writer."""
    update = case.startswith("update")
    fast = case in ("model", "forced")
    background = case in ("background", "update_background")
    forced = case == "forced"
    reason = "离线更新排空" if update else "终端执行 my-agent gateway restart"
    lane = json.dumps([owner_id, "fixture-thread"], separators=(",", ":"))
    refs = []
    if background:
        refs.append({"reason": "background_future_unsettled", "ref": lane})
    if forced:
        # Fast drain could not prepare a resume for this background slice; no tool in flight.
        refs.append({"reason": "background_slice_running", "ref": lane})
    models = [{"reason": "model_call_retained", "ref": "fixture-call"}] if case == "model" else []
    blockers = []
    if refs:
        encoded = json.dumps(refs[0], sort_keys=True, separators=(",", ":")).encode()
        blockers.append({"reason": refs[0]["reason"], "count": 1,
                         "digest": "sha256:" + hashlib.sha256(encoded).hexdigest()})
    receipt = {
        "mode": "fast" if fast else "drain",
        "phases": [{"name": name, "ms": 0, "status": "pending"} for name in _PHASES],
        "budgets": {"turn_wait_seconds": 0.0, "drain_seconds": 2.0, "handover_seconds": 30.0},
        "http_capacity": {}, "blockers": blockers,
    }
    status = ("forced_after_drain_timeout" if forced else "safe_background_handoff" if background
              else "safe_model_handoff" if models else "clean_drain")
    cleanup = {
        "status": status, "pid": 17, "termination_status": "stopped", "termination_reason": reason,
        "shutdown_mode": "cancel_active", "drain_complete": not (refs or models), "alive_threads": [],
        "background_blockers": refs + models, "unresolved_operation_refs": refs, "continuation_refs": models,
        "interrupted_model_calls": 0, "host_shutdown_executors": 0, "surviving_background_sessions": 0,
        "updated_at": 1002.0, "handover_allowed": True, "forced_after_drain_timeout": forced,
        **({"predecessor_exit_required": True} if refs or models else {}),
    }
    return {
        "schema": "gateway_restart_completed.v1", "request_id": "gwrestart-1000-aaaaaaaaaaaa",
        "operation": "stop_for_update" if update else "restart", "target_pid": 17,
        **({"target_process_identity": dict(identity)} if identity["start_time"] is not None else {}),
        "requester": {"kind": "cli"}, "reason": reason, "requested_at": 1000.0,
        "additional_requesters": [], "restart_receipt": receipt, "old_pid": 17,
        "old_process_started_at": 900.0, "old_process_identity": dict(identity), "drained_at": 1001.0,
        "active_turns_at_exit": int(fast), "unresolved_operation_refs": refs, "cleanup_result": cleanup,
        **({"restart_mode": "fast"} if fast else {}),
        **({"forced_after_drain_timeout": True, "executing_tools_at_exit": 0, "executing_tools": []}
           if forced else {}),
        **({"background_resume_refs": [{"lane": lane, "resume": True, "reselect_lane": True}]}
           if background else {}),
    }


@pytest.fixture(params=_RELEASES)
def host(tmp_path, request, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=GatewayInboxPolicy(0, 0, 0, 0))
    paths.processing.mkdir(parents=True)
    original = {"host_id": "fixture-host", "pid": 17, "start_time": request.param}
    state = SimpleNamespace(paths=paths, marker=paths.root / "gateway_restart.completed",
                            original=original, now=1003.0, live=False, seen=[])
    clock = SimpleNamespace(time=lambda: state.now, monotonic=time.monotonic)

    def observe(identity):
        assert identity == original
        state.seen.append(identity)
        return state.live

    for module in (service, recovery, gateway_process, gateway_restart_handover):
        monkeypatch.setattr(module, "time", clock)
    for module in (daemon_metadata, background_restart_recovery):
        monkeypatch.setattr(module, "process_identity_is_live", observe)
    for module in (gateway_process, gateway_restart_handover):
        monkeypatch.setattr(module, "is_pid_alive", lambda _: pytest.fail("PID-only exit proof"))
    for module in (gateway_process, request_ready_index, request_worker):
        monkeypatch.setattr(module, "os", SimpleNamespace(getpid=lambda: 19))
    monkeypatch.setattr(gateway_process, "get_running_pid", lambda _: None)
    monkeypatch.setattr(gateway_process, "write_pid_record", lambda *a, **kw: None)
    monkeypatch.setattr(gateway_process, "_recover_gateway_stale_attempts",
                        lambda _: {"count": 0, "error": None, "unidentified": []})
    monkeypatch.setattr(runtime_file_retention, "start_gateway_terminal_packing", lambda *a, **kw: None)
    return state


def _processing(host, owner):
    home = home_paths(host.paths.root.parent / "home")
    scoped = resolve_owner_home(home.root, owner)
    agent = SimpleNamespace(
        home_paths=home_paths_with_owner(home, scoped), conversation_store=None,
        config=SimpleNamespace(my_agent_owner_provider=owner.provider, my_agent_owner_kind=owner.owner_kind,
                               my_agent_owner_id=owner.owner_id, gateway_request_max_attempts=2,
                               gateway_processing_timeout_seconds=60, retention_scan_slice_entries=4,
                               retention_scan_slice_ms=5000),
        subagents=SimpleNamespace(workspace=scoped.home_dir / "subagents"),
    )
    host.context = SimpleNamespace(agent=agent, paths=host.paths, process_started_at=host.now,
                                   process_identity={"host_id": "fixture-host", "pid": 19, "start_time": 18001})
    payload = {"id": "fixture-request", "kind": "ask", "status": "processing", "prompt": "fixture",
               "channel": "tui" if owner.provider == "local" else owner.provider, "user_id": owner.owner_id,
               "owner_id": scoped.owner_id, REQUEST_OWNER_KEY: asdict(owner),
               "metadata": {"conversation_thread_id": "fixture-thread", "run_id": "fixture-run"},
               "created_at": 995.0, "started_at": 996.0, "lease_heartbeat_at": 999.0,
               "lease_process_identity": dict(host.original), "execution_attempt_id": "fixture-attempt",
               "lease_owner": "fixture-worker", "lease_epoch": 3}
    host.processing = host.paths.processing / "fixture-request.json"
    write_json_file_atomic(host.processing, payload)
    return payload


def _setup(host):
    return gateway_process._cmd_gateway_run_setup(host.context.agent, host.paths, context=host.context)


def _assert_requeued(host, payload, *, planned):
    assert not host.processing.exists()
    pending = read_json_file(host.paths.inbox / host.processing.name)
    assert pending["status"] == "pending"
    assert frozen_request_owner(pending) == frozen_request_owner(payload)
    for key in ("id", "owner_id", "channel", "user_id", "metadata", "prompt"):
        assert pending[key] == payload[key]
    resume = pending["active_turn_recovery"]
    assert resume["dead_execution_attempt_id"] == payload["execution_attempt_id"]
    assert resume["dead_lease_epoch"] == 3 and resume["request_id"] == payload["id"]
    assert resume["cause"] == ("gateway_safe_restart" if planned else "gateway_restart")
    assert resume["unplanned_resume_count"] == (0 if planned else 1)
    assert resume["first_eligible_at"] == host.now + (0 if planned else 10)


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("case", ["clean", "forced", "model", "background", "update", "update_background"])
def test_upgrade_takes_exact_generation_once_and_requeues_original(host, owner, case):
    payload = _processing(host, owner)
    marker = _published(host.original, payload["owner_id"], case)
    write_json_file_atomic(host.marker, marker)
    original = host.marker.read_bytes()
    for host.live in (True, None):
        assert gateway_restart_handover.take_restart_marker(host.paths) is None
        assert host.marker.read_bytes() == original
    host.live = False
    assert gateway_restart_handover.take_restart_marker(host.paths, consume=False) == marker
    assert host.marker.read_bytes() == original
    host.seen.clear()
    assert _setup(host) == (1, 19)
    assert not host.marker.exists() and gateway_restart_handover.take_restart_marker(host.paths) is None
    state = read_json_file(host.paths.state)
    assert state["restart_request_id"] == marker["request_id"] and state["restart_receipt"] == marker["restart_receipt"]
    assert state["cleanup_result"]["status"] == marker["cleanup_result"]["status"]
    _assert_requeued(host, payload, planned=True)
    assert _setup(host) == (0, 19)


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("live", [False, True, None])
def test_unobserved_birth_only_allows_independent_lease_recovery(host, owner, live):
    payload = _processing(host, owner)
    marker = _published({**host.original, "start_time": None}, payload["owner_id"], "clean")
    write_json_file_atomic(host.marker, marker)
    original = host.marker.read_bytes()
    host.live = live
    assert gateway_restart_handover.take_restart_marker(host.paths) is None
    assert not host.seen  # an incomplete generation is never probed as if complete
    assert _setup(host) == (int(live is False), 19)
    assert host.marker.read_bytes() == original and "restart_request_id" not in read_json_file(host.paths.state)
    assert host.seen  # the request's own complete lease, independent of the unusable marker
    if live is False:
        _assert_requeued(host, payload, planned=False)
    else:
        assert read_json_file(host.processing) == payload and not (host.paths.inbox / host.processing.name).exists()


@pytest.mark.parametrize("case", ["missing_identity", "target_birth", "target_pid", "missing_cleanup",
                                  "missing_request", "pending", "veto", "expired", "invalid_time"])
def test_upgrade_rejects_incomplete_or_conflicting_proof_without_consumption(host, case):
    marker = _published(host.original, "main", "clean")
    if case == "missing_identity":
        del marker["old_process_identity"]
    elif case == "target_birth":
        marker["target_process_identity"]["start_time"] = "another-birth"
    elif case == "target_pid":
        marker["target_pid"] = 18
    elif case == "missing_cleanup":
        del marker["cleanup_result"]
    elif case == "missing_request":
        del marker["request_id"]
    elif case == "pending":
        marker["cleanup_result"] = {"status": "pending"}
    elif case == "veto":
        marker["cleanup_result"]["handover_allowed"] = False
    elif case == "expired":
        host.now = marker["drained_at"] + 601.0
    elif case == "invalid_time":
        marker["drained_at"] = "NaN"
    write_json_file_atomic(host.marker, marker)
    before = host.marker.read_bytes()
    assert gateway_restart_handover.take_restart_marker(host.paths) is None
    assert host.marker.read_bytes() == before
