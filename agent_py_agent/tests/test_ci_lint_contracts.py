"""逐项保留接口收窄前的调用、交付和缓存合同；全部使用内存替身或合成目录。"""
from __future__ import annotations

import hashlib
import inspect
import subprocess
from collections import OrderedDict
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from agent_py_agent import runtime_sdk
from agent_py_agent.agent.common import process_spawn
from agent_py_agent.agent.gateway_parts import (
    inbox_fairness,
    io,
    recovery_pending_index,
    request_ready_index,
)
from agent_py_agent.agent.scheduler.repository import SchedulerConflictError, SchedulerRepository
from agent_py_agent.agent.tooling.mcp_client import RegistryMCPClient
from agent_py_agent.agent.user_space import context_bundle_tool_manifest as manifests
from agent_py_agent.cli import gateway_loops


def test_sdk_json_forwards_only_supported_fields_and_reads_both_body_forms(tmp_path, monkeypatch):
    file = tmp_path / "body.json"
    file.write_text('{"source":"file"}')
    send = Mock(side_effect=[{"body": b'{"source":"memory"}'}, {"body": None, "body_path": file}])
    monkeypatch.setattr(runtime_sdk, "credential_request", send)
    payload = {"value": 5}
    headers = {"Accept": "application/json"}
    assert runtime_sdk.credential_json("demo", "POST", "/echo", headers=headers, body=payload) == {"source": "memory"}
    send.assert_called_once_with("demo", "POST", "/echo", headers=headers, body=payload)
    assert runtime_sdk.credential_json("demo", "GET", "/echo") == {"source": "file"}
    with pytest.raises(TypeError):
        runtime_sdk.credential_json("demo", "GET", "/echo", unsupported=1)
    assert send.call_count == 2


@pytest.mark.parametrize("parallel_safe", [None, False, True])
def test_registry_keeps_metadata_authority_and_parallel_choice(parallel_safe):
    transport, metadata = object(), {"source": "demo"}
    catalog = SimpleNamespace(transport=transport)
    server = SimpleNamespace(catalog=catalog, call_tool=Mock(return_value={"content": "ready"}))
    lease = SimpleNamespace(reserve_call=Mock(return_value=nullcontext(server)), require_open=Mock())
    authority = Mock()
    result = RegistryMCPClient.call_tool(lease, "echo", {"value": 3}, transport=transport, catalog=catalog,
                                         authority_check=authority, request_meta=metadata, parallel_safe=parallel_safe)
    assert result == {"content": "ready"}
    lease.reserve_call.assert_called_once_with(acquire=False)
    args, kwargs = server.call_tool.call_args
    assert args == ("echo", {"value": 3}) and kwargs["transport"] is transport
    assert kwargs["request_meta"] is metadata and kwargs["parallel_safe"] is parallel_safe
    kwargs["authority_check"]()
    authority.assert_called_once_with()
    lease.require_open.assert_called_once_with()


def test_spawn_stdlib_entries_keep_exact_forwarding(monkeypatch):
    run, popen = Mock(), Mock()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    assert process_spawn.spawn_run(["synthetic"], 8, text=True, check=False) is run.return_value
    run.assert_called_once_with(["synthetic"], 8, text=True, check=False)
    assert process_spawn.spawn_popen(args=["synthetic"], cwd="fixture") is popen.return_value
    popen.assert_called_once_with(args=["synthetic"], cwd="fixture")
    assert tuple(inspect.signature(process_spawn.spawn_run).parameters) == (
        "popenargs", "input", "capture_output", "timeout", "check", "kwargs")


def test_native_run_consumes_only_run_options_and_keeps_conflicts(monkeypatch):
    process = MagicMock(args=["synthetic"])
    process.communicate.return_value = ("echo", "")
    process.poll.return_value = 0
    start = Mock(return_value=nullcontext(process))
    monkeypatch.setattr(process_spawn, "spawn_popen", start)
    result = process_spawn.spawn_run(["synthetic"], 8, text=True, input="test", capture_output=True, timeout=4, check=True)
    start.assert_called_once_with(["synthetic"], 8, text=True, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.communicate.assert_called_once_with("test", timeout=4)
    assert (result.returncode, result.stdout, result.stderr) == (0, "echo", "")
    with pytest.raises(ValueError):
        process_spawn.spawn_run(["synthetic"], stdin=subprocess.PIPE, input=b"bytes")
    with pytest.raises(ValueError):
        process_spawn.spawn_run(["synthetic"], stdout=subprocess.PIPE, capture_output=True)
    assert start.call_count == 1


def test_stats_worker_forwards_period_and_closes_census_on_error(monkeypatch):
    census, stop, thread = Mock(), Mock(), Mock()
    tick = Mock(side_effect=[None, RuntimeError("sample")])
    monkeypatch.setattr(io, "GatewayQueueCensus", Mock(return_value=census))
    monkeypatch.setattr(gateway_loops, "threading", SimpleNamespace(Thread=thread, Lock=nullcontext, Event=lambda: stop))
    monkeypatch.setattr(gateway_loops, "_run_periodic_ticks", tick)
    gateway_loops._gateway_heartbeat_loop(SimpleNamespace(paths=object()), SimpleNamespace(is_set=lambda: False))
    thread.return_value.start.assert_called_once_with()
    spec = thread.call_args.kwargs
    with pytest.raises(RuntimeError, match="sample"):
        spec["target"](*spec["args"], **spec["kwargs"])
    tick.assert_called_with(*spec["args"], **spec["kwargs"])
    census.close.assert_called_once_with()
    stop.set.assert_called_once_with()


def test_legacy_freeze_happens_only_before_definition_change_and_after_cas(monkeypatch):
    repo = object.__new__(SchedulerRepository)
    legacy = {"job_id": "demo", "version": 8, "status": "active"}
    monkeypatch.setattr(repo, "_require_job", lambda store, key: store["jobs"][key])
    adopt = Mock(return_value=[])
    monkeypatch.setattr(repo, "_read_legacy_targets", adopt)
    rows = [{"run_id": "old", "status": "queued"}, {"run_id": "active", "status": "running"},
            {"run_id": "bound", "status": "queued", "credential_targets": ["synthetic"]}]
    scan = Mock(return_value=rows)
    monkeypatch.setattr(repo, "_runs_for_jobs", scan)
    store = {"jobs": {"demo": legacy}, "runs": {run["run_id"]: run for run in rows}}
    with pytest.raises(SchedulerConflictError):
        repo._require_job_for_definition_change(store, "demo", 7)
    adopt.assert_not_called()
    repo._require_mutable_job(store, "demo", 8)
    repo._require_job_for_definition_change(store, "demo", 8)
    scan.assert_not_called()
    store["jobs"]["demo"] = legacy
    adopted = repo._require_job_for_definition_change(store, "demo", 8)
    scan.assert_called_once_with(store, {"demo"})
    assert store["runs"]["old"]["credential_targets"] == adopted["credential_targets"] == []
    assert store["runs"]["old"]["credential_targets"] is not adopted["credential_targets"]
    assert store["runs"]["active"] is rows[1] and store["runs"]["bound"] is rows[2]


def test_idle_proof_writers_preserve_flat_slots(tmp_path, monkeypatch):
    proofs = OrderedDict()
    monkeypatch.setattr(recovery_pending_index, "_IDLE_PROOFS", proofs)
    basis = (object(), ("stamp",))
    inbox_fairness._remember_ledger_idle(((("inbox",), basis), None), 11)
    recovery_pending_index.RecoveryPendingIndex(tmp_path)._remember_kind_idle(
        ((("kind",), basis), None), (None,) * 5 + (12,), 17)
    request_ready_index._remember_ready_settled(((("ready",), basis), None), "new", ["sweep"], ["audit", 23])
    assert proofs[("inbox",)][:-1] == (*basis, 11)
    assert proofs[("kind",)][:-1] == (*basis, 12.0, 17)
    assert proofs[("ready",)][:-1] == (*basis, "new", ("sweep",), ("audit", 23))


def test_manifest_chunking_matches_file_digest_and_roundtrips(tmp_path):
    payload = {"tools": [{"name": "示例"}]}
    raw = manifests.manifest_content_text(payload).encode()
    expected = hashlib.sha256(raw).hexdigest()
    assert manifests._sha256_bytes([raw[:5], b"", raw[5:]]) == expected
    summary = manifests.build_tool_manifest_summary(payload, SimpleNamespace(owner_home_dir=tmp_path), save=True)
    assert summary["manifest_sha256"] == expected and Path(summary["manifest_ref"]).read_bytes() == raw
    snapshot = tmp_path / "memory_archive" / "snapshots" / "test.json"
    assert manifests.load_bundle_tool_manifest({"tool_manifest": summary}, snapshot_path=snapshot) == payload


def test_scheduler_lane_and_inline_paths_keep_distinct_deadline_contracts():
    from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentScheduler

    scheduler = object.__new__(BackgroundMainAgentScheduler)
    inline = scheduler._enqueue_scheduler_runs = Mock()
    submit = scheduler._gateway_submit_scheduler_lane = Mock(side_effect=[True, False])
    scheduler._advance_scheduler_runs_step(now=1)
    inline.assert_called_once_with(now=1)
    submit.assert_not_called()
    scheduler._advance_scheduler_runs_step(now=2, deadline=0.0)
    submit.assert_called_once_with(scheduler, 2)
    inline.assert_called_once_with(now=1)
    scheduler._advance_scheduler_runs_step(now=3, deadline=7.0)
    inline.assert_called_with(now=3, deadline=7.0)
