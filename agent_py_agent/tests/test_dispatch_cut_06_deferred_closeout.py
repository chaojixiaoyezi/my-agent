"""Tests for dispatch-cut 06: deferred closeout reuses _processing_recovery_evidence via ContextVar."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import recovery, terminal_closeout_due
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import _RecoveryContext
from agent_py_agent.agent.settings.config import AgentConfig


def _make_closeout_env(tmp_path: Path):
    gw_root = tmp_path / "gateway"
    gw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = gateway_paths_from_root(gw_root)
    for folder in (
        paths.inbox, paths.processing, paths.terminal, paths.done, paths.failed,
        paths.responses, paths.root / "terminal_closeout_due", paths.root / "projection_state",
    ):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    agent = SimpleNamespace(config=AgentConfig())
    return paths, agent


def _seed_processing_and_due(paths, req_id: str, attempt_id: str, *, owner_id: str, with_terminal: bool) -> tuple[Path, Path]:
    now = time.time()
    proc_path = paths.processing / f"{req_id}.json"
    proc_path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_request.v1",
                "id": req_id,
                "kind": "ask",
                "status": "processing",
                "execution_attempt_id": attempt_id,
                "lease_epoch": 1,
                "owner_id": owner_id,
                "created_at": now - 20.0,
                "claimed_at": now - 10.0,
                "lease_expires_at": now + 300.0,
                "heartbeat_at": now,
                "pid": os.getpid(),
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    if with_terminal:
        term_path = paths.terminal / f"{req_id}.json"
        term_path.write_text(
            json.dumps(
                {
                    "schema_version": "gateway_terminal_request.v1",
                    "id": req_id,
                    "status": "done",
                    "owner_id": owner_id,
                    "created_at": now - 20.0,
                    "finished_at": now - 5.0,
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
    due_name = terminal_closeout_due._record_name(owner_id, req_id, attempt_id)
    due_path = paths.root / "terminal_closeout_due" / due_name
    due_path.write_text(
        json.dumps(
            {
                "schema_version": "gateway_terminal_closeout_due.v1",
                "request_id": req_id,
                "execution_attempt_id": attempt_id,
                "domain": owner_id,
                "deferred_at": now - 5.0,
                "next_retry_at": now - 1.0,
                "failures": 0,
                "poison": False,
                "last_outcome": "deferred",
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return proc_path, due_path


def test_deferred_closeout_equivalence_writes_renames_deletions_and_attempt_mismatch(tmp_path, monkeypatch):
    paths, agent = _make_closeout_env(tmp_path)
    ctx = _RecoveryContext(time.time(), 1, 60, False, agent, None)

    # (1) Moot entry (no terminal, no intent) for local/main settles and unlinks due record.
    _proc1, due1 = _seed_processing_and_due(paths, "co-tui-moot", "att-1", owner_id="local/main", with_terminal=False)
    assert recovery.recover_deferred_terminal_closeouts(paths, ctx) is None
    assert not due1.exists()

    # (2) Deleted processing file (e.g. already archived/renamed away) for Feishu owner settles due record.
    proc2, due2 = _seed_processing_and_due(paths, "co-feishu-gone", "att-2", owner_id="feishu-user-syn-01", with_terminal=False)
    proc2.unlink()
    assert recovery.recover_deferred_terminal_closeouts(paths, ctx) is None
    assert not due2.exists()

    # (3) Renamed/rewritten processing file with newer attempt_id settles stale due record without running recovery.
    proc3, due3 = _seed_processing_and_due(paths, "co-feishu-epoch", "att-old", owner_id="feishu-user-syn-01", with_terminal=True)
    payload3 = json.loads(proc3.read_text(encoding="utf-8"))
    payload3["execution_attempt_id"] = "att-new"
    tmp_file = proc3.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(payload3), encoding="utf-8")
    os.replace(tmp_file, proc3)
    called = [0]
    real_rec = recovery._recover_one_processing_request

    def spy_rec(*args, **kwargs):
        called[0] += 1
        return real_rec(*args, **kwargs)

    monkeypatch.setattr(recovery, "_recover_one_processing_request", spy_rec)
    assert recovery.recover_deferred_terminal_closeouts(paths, ctx) is None
    assert not due3.exists()
    assert called[0] == 0


def test_deferred_closeout_regression_guard_single_evidence_probe_per_non_moot_entry(tmp_path, monkeypatch):
    paths, agent = _make_closeout_env(tmp_path)
    ctx = _RecoveryContext(time.time(), 1, 60, False, agent, None)

    # Non-moot entries (one local/main, one Feishu user owner) with committed terminal evidence.
    _seed_processing_and_due(paths, "co-tui-live", "att-tui", owner_id="local/main", with_terminal=True)
    _seed_processing_and_due(paths, "co-feishu-live", "att-fs", owner_id="feishu-user-syn-01", with_terminal=True)

    # Stub _recover_processing_terminal so the test focuses cleanly on evidence probing without full actor teardown.
    monkeypatch.setattr(recovery, "_recover_processing_terminal", lambda *_a, **_kw: "archived")
    monkeypatch.setattr(recovery, "validated_gateway_request_fingerprint", lambda *_a, **_kw: None)

    evidence_calls: list[str] = []
    real_evidence = recovery._processing_recovery_evidence

    def spy_evidence(paths_, request_path, payload, context):
        evidence_calls.append(request_path.stem)
        return real_evidence(paths_, request_path, payload, context)

    monkeypatch.setattr(recovery, "_processing_recovery_evidence", spy_evidence)

    recovery.recover_deferred_terminal_closeouts(paths, ctx)
    # 2 non-moot entries -> must call _processing_recovery_evidence ONCE each (2 total), NOT twice each (4 total)!
    assert len(evidence_calls) == 2, f"expected 1 evidence probe per non-moot entry (2 total), got {len(evidence_calls)}: {evidence_calls}"
    assert set(evidence_calls) == {"co-tui-live", "co-feishu-live"}
