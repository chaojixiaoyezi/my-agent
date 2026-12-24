"""进程心跳、混合期请求续租与原执行栅栏的行为回归。"""
from __future__ import annotations

import errno
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_metadata, lease_service
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import (
    gateway_lock_retirement_scope,
    read_json_file,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import (
    gateway_stale_processing,
    recover_gateway_processing_requests_report,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    bind_request_owner,
    frozen_request_owner,
)
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli.gateway_loops import _write_gateway_heartbeat
from agent_py_agent.tests.kept_helpers import kept_bytes, kept_exists
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact


def _agent(paths, timeout):
    return SimpleNamespace(subagents=SimpleNamespace(workspace=paths.root),
                           config=SimpleNamespace(gateway_processing_timeout_seconds=timeout))


def _claim(paths):
    _, path, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="进程租约回归", save=False))
    return claim_request(paths, path)


@pytest.mark.parametrize(("timeout", "interval"), [(900, 60.0), (30, 5.0)])
def test_bridge_uses_original_heartbeat_and_fences_legacy_write(tmp_path, monkeypatch, timeout, interval):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    agent = _agent(paths, timeout)
    _write_gateway_heartbeat(paths, agent, status="running", pid=os.getpid())
    claim = _claim(paths)
    request = read_json_file(claim.path)
    assert request["lease_process"] == {"worker": "C", "generation": "", "mode": "bridge"}
    assert request["lease_process_identity"] == read_json_file(paths.heartbeat)["process_identity"]
    scheduled = []
    monkeypatch.setattr(lease_service.LEASE_TICKS, "start", lambda pending, delay: scheduled.append(delay))
    stop, heartbeat = lease_service.start_lease_heartbeat(
        agent, claim.path, request_id=claim.request_id, worker_id=claim.lease_owner,
        execution_attempt_id=claim.execution_attempt_id, lease_epoch=claim.lease_epoch,
        lease_process=request["lease_process"],
    )
    try:
        assert scheduled == [interval]
        current = lease_service.refresh_processing_lease_report(
            claim.path, request_id=claim.request_id, worker_id=claim.lease_owner,
            execution_attempt_id=claim.execution_attempt_id, lease_epoch=claim.lease_epoch,
        )
        assert current.ok
        before = kept_bytes(claim.path)
        for owner, attempt, epoch in [
            ("previous", claim.execution_attempt_id, claim.lease_epoch),
            (claim.lease_owner, "previous", claim.lease_epoch),
            (claim.lease_owner, claim.execution_attempt_id, claim.lease_epoch + 1),
            ("", "", 0),
        ]:
            stale = lease_service.refresh_processing_lease_report(
                claim.path, request_id=claim.request_id, worker_id=owner, execution_attempt_id=attempt, lease_epoch=epoch,
            )
            assert stale.outcome == lease_service.LeaseRefreshOutcome.FENCED
            assert kept_bytes(claim.path) == before
    finally:
        stop.set()
        heartbeat.join(timeout=2)
    assert not heartbeat.is_alive()


def test_old_drain_required_to_retire_request_writes(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    agent = _agent(paths, 900)
    _, old = _old_birth(True)
    _write_stop_fact(paths, identity=old)
    with standalone_lifecycle_guard(paths.root) as lifecycle, gateway_lock_retirement_scope(paths, lifecycle) as drained:
        assert drained
        write_json_file_atomic(paths.state, {"status": "running", "pid": os.getpid(), "started_at": time.time(),
                                             "process_identity": build_process_identity()})
        _write_gateway_heartbeat(paths, agent, status="running", pid=os.getpid())
        claim = _claim(paths)
        request = read_json_file(claim.path)
        assert request["lease_process"]["mode"] == "process"
        before = kept_bytes(claim.path)
        scheduled = []
        monkeypatch.setattr(lease_service.LEASE_TICKS, "start", lambda pending, delay: scheduled.append(delay))
        stop, heartbeat = lease_service.start_lease_heartbeat(
            agent, claim.path, request_id=claim.request_id, worker_id=claim.lease_owner,
            execution_attempt_id=claim.execution_attempt_id, lease_epoch=claim.lease_epoch,
            lease_process=request["lease_process"],
        )
        try:
            assert not scheduled
            assert heartbeat.is_alive()
            assert kept_bytes(claim.path) == before
        finally:
            stop.set()
            heartbeat.join(timeout=2)
    assert not heartbeat.is_alive()
    _write_gateway_heartbeat(paths, agent, status="running", pid=os.getpid())
    assert read_json_file(paths.heartbeat)["request_lease_mode"] == "bridge"


def test_missing_heartbeat_with_live_birth_preserves_original_turn(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    _write_gateway_heartbeat(paths, _agent(paths, 900), status="running", pid=os.getpid())
    claim = _claim(paths)
    request = read_json_file(claim.path)
    assert request["lease_process"]
    request["lease_heartbeat_at"] = time.time() - 1000
    write_json_file_atomic(claim.path, request)
    paths.heartbeat.unlink()
    before = kept_bytes(claim.path)
    report = recover_gateway_processing_requests_report(paths, timeout_seconds=1)
    assert not report.load_errors
    assert report.summary["checked"] == 1
    assert report.summary["requeued"] == report.summary["failed"] == 0
    assert kept_bytes(claim.path) == before


@pytest.mark.parametrize(("lease", "code"), [
    ({"worker": 1, "generation": "old-generation", "mode": "bridge"}, "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED"),
    ({"worker": "C", "generation": "old-generation", "mode": "process"}, "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED"),
    ({"mode": "process"}, "GATEWAY_STANDALONE_SOURCE_UNPROVEN"),
])
@pytest.mark.parametrize("stage", ["pending", "processing", "processing_with_terminal"])
def test_unproven_lease_preserves_original_request(tmp_path, lease, code, stage):
    from agent_py_agent.agent.gateway_parts.recovery import _terminal_gateway_request_payload
    from agent_py_agent.agent.gateway_parts.standalone_sources import StandaloneSourceUnproven

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    _, path, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="核验原始租约", save=False))
    if stage != "pending":
        path = claim_request(paths, path).path
    original = read_json_file(path)
    canonical = paths.terminal / path.name
    if stage == "processing_with_terminal":
        # 模拟已写入同请求的原始终态、尚未移走 processing 的崩溃窗口。
        receipt = _terminal_gateway_request_payload(path.stem, original, {"id": path.stem, "ok": True, "status": "done"})
        write_json_file_atomic(canonical, receipt)
        canonical_before = kept_bytes(canonical)
    write_json_file_atomic(path, dict(original, lease_process=lease))
    before = kept_bytes(path)
    if stage != "pending":
        report = recover_gateway_processing_requests_report(paths, startup=True)
        assert report.summary["checked"] == 1
        assert report.summary["requeued"] == report.summary["failed"] == report.summary["archived"] == 0
        assert [error["error_code"] for error in report.load_errors] == [code]
        assert not kept_exists(paths.inbox / path.name)
    else:
        with pytest.raises(StandaloneSourceUnproven) as error:
            claim_request(paths, path)
        assert error.value.error_code == code
        assert not kept_exists(paths.processing / path.name)
    assert kept_bytes(path) == before
    assert not kept_exists(paths.done / path.name)
    if stage == "processing_with_terminal":
        assert kept_bytes(canonical) == canonical_before
    else:
        assert not kept_exists(canonical)


def test_new_claim_requires_its_own_heartbeat_to_enable_process_mode(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    _, path, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="新代次领取", save=False))
    previous = {"worker": "C", "generation": "", "mode": "process"}
    write_json_file_atomic(path, dict(read_json_file(path), lease_process=previous))
    claim = claim_request(paths, path)
    assert claim is not None
    request = read_json_file(claim.path)
    assert request["lease_process_identity"] == build_process_identity()
    assert "lease_process" not in request


@pytest.mark.parametrize("channel", ["local", "feishu"], ids=["local-main", "feishu-scoped"])
@pytest.mark.parametrize(("observed_birth", "expected_live"), [(202, False), (101, True), (None, None)])
def test_process_lease_recovery_after_eperm_verifies_original_birth(tmp_path, monkeypatch, channel, observed_birth, expected_live):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    base = SimpleNamespace(
        config=SimpleNamespace(gateway_per_user_owner_scoping=True),
        home_paths=SimpleNamespace(root=tmp_path),
    )
    expected_owner = OwnerIdentity.local_main()
    user = "local-agent"
    options = {}
    if channel == "feishu":
        user = "ou_wave_p"
        expected_owner = OwnerIdentity.provider_user(channel, user)
        options = {"channel_chat_type": "p2p", "channel_chat_id": "oc_wave_p"}
    request_id, pending, _ = submit_gateway_ask(
        paths, params=GatewayAskParams(
            prompt="进程出生代次", save=False, channel=channel, chat_session_id="lease-recovery",
            canonical_user_id=user, channel_user_id=user, **options,
        ),
    )
    write_json_file_atomic(pending, bind_request_owner(base, read_json_file(pending)))
    claim = claim_request(paths, pending)
    assert claim is not None
    payload = read_json_file(claim.path)
    assert frozen_request_owner(payload) == expected_owner
    pid = 876543
    identity = {"host_id": daemon_metadata.process_host_id(), "pid": pid, "start_time": 101}
    payload.update(lease_process={"worker": "C", "generation": "", "mode": "process"}, lease_process_identity=identity)
    write_json_file_atomic(claim.path, payload)
    before = kept_bytes(claim.path)
    kill = daemon_metadata.os.kill
    observe = daemon_metadata._process_start_observation

    def deny_signal(process_id, signal):
        if process_id != pid:
            return kill(process_id, signal)
        assert signal == 0
        raise PermissionError(errno.EPERM, "观察不到原 PID 的信号权限")

    def observe_birth(process_id, recorded_start=None):
        if process_id != pid:
            return observe(process_id, recorded_start)
        assert recorded_start == 101
        return observed_birth

    monkeypatch.setattr(daemon_metadata.os, "kill", deny_signal)
    monkeypatch.setattr(daemon_metadata, "_process_start_observation", observe_birth)
    assert daemon_metadata.process_identity_is_live(identity) is expected_live
    assert [item["request_id"] for item in gateway_stale_processing(paths, timeout_seconds=1)] == (
        [request_id] if expected_live is False else []
    )

    receipt = recover_gateway_processing_requests_report(paths, startup=True, timeout_seconds=1)
    assert not receipt.load_errors
    assert receipt.summary["checked"] == 1
    if expected_live is False:
        assert receipt.summary["requeued"] == 1
        assert not kept_exists(claim.path)
        assert frozen_request_owner(read_json_file(pending)) == expected_owner
    else:
        assert receipt.summary["requeued"] == receipt.summary["failed"] == 0
        assert kept_bytes(claim.path) == before
        assert not kept_exists(pending)
