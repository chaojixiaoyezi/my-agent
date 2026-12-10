"""QU-20261209: curator transaction-recovery maintenance vs the owner-quota baseline.

Live symptom (Feishu owner ``u-1``, the only owner with a finite ``max_disk_mb``): every
``run_if_due`` first runs curator maintenance, whose orphan-transaction pass rewrites
``memory/curator/transaction_recovery.json`` outside any quota admission.  The curator batch commit
of the same tick then verifies the ``memory/curator`` directory digest, finds the undeclared
replacement, invalidates the ledger and refuses with ``reconciliation_pending``.  The owner
maintenance reconcile clears the ledger, and the next hourly tick repeats it: a permanent refusal
(``CURATOR_COMMIT_FAILED`` and the replay breaker) although nothing outside the host wrote anything.

The tree mirrors the live ``u-1`` owner layout (quota policy file verbatim, >128 billed entries so the
admission takes the verified-baseline path instead of a full snapshot).  The recovery cursor, quota
ledger, curator state and run records are produced by the production writers.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.curator_commit import (
    CuratorBatchCommit,
    CuratorBatchCommitter,
)
from agent_py_agent.agent.memory_store.curator_run_log import CuratorRunLog, CuratorRunRecord
from agent_py_agent.agent.memory_store.curator_state import (
    CuratorSuccessCommit,
    MemoryCuratorStateStore,
)
from agent_py_agent.agent.memory_store.daily import DailyMemoryStore
from agent_py_agent.agent.user_space.owner_quota import (
    owner_logical_usage_bytes,
    owner_quota_enforcer_from_policy,
    reconcile_owner_quota_slice,
)

# Verbatim key set and values of the live u-1 ``quota.json`` (the only finite owner quota on the host).
_LIVE_QUOTA_POLICY = {
    "max_active_agents": 1000,
    "max_depth": 4,
    "max_disk_mb": 102400,
    "max_subagents": 50,
    "schema_version": "quota.v1",
}
# TUI and Feishu owners share the curator/quota code path; only the owner-home location differs.
_OWNER_HOMES = {
    "local/main": ("owners", "local", "main"),
    "feishu": ("owners", "providers", "feishu", "users", "ou_0123456789abcdef0123456789abcdef"),
}


def _owner_tree(tmp_path: Path, home: tuple[str, ...]) -> Path:
    """Mirror the live u-1 layout (directory names and shard counts); file bodies are placeholders."""
    root = tmp_path.joinpath(*home)
    (root / "quota.json").parent.mkdir(parents=True)
    (root / "quota.json").write_text(json.dumps(_LIVE_QUOTA_POLICY, indent=2, sort_keys=True) + "\n")
    shards = root / "memory" / "candidates.jsonl.records"
    shards.mkdir(parents=True)
    for index in range(54):
        (shards / f"{index:04x}.jsonl").write_text('{"placeholder": "candidate shard"}\n')
    messages = root / "workspace" / "runtime" / "workspaces" / "ou-037d3bd5ce9e" / "conversations" / "messages"
    messages.mkdir(parents=True)
    for index in range(120):
        (messages / f"thread-{index:016x}.jsonl").write_text('{"placeholder": "message row"}\n')
    (root / "audit").mkdir()
    (root / "audit" / "2026-12-05.jsonl").write_text('{"placeholder": "audit row"}\n')
    return root


def _committer(root: Path) -> CuratorBatchCommitter:
    enforcer = owner_quota_enforcer_from_policy(root)
    memory = root / "memory"
    return CuratorBatchCommitter(
        candidate_service=CandidateService(memory / "candidates.jsonl", quota_enforcer=enforcer),
        daily_store=DailyMemoryStore(memory / "daily", quota_enforcer=enforcer),
        state_store=MemoryCuratorStateStore(memory / "curator" / "state.json"),
        run_log=CuratorRunLog(memory / "curator" / "runs"),
    )


def _reconcile(root: Path) -> dict:
    for _ in range(20):
        reconcile_owner_quota_slice(root, max_entries=100000, max_ms=60000)
        ledger = json.loads((root / ".owner-quota-ledger.json").read_text())
        if ledger["dirty_since"] is None and ledger["reconcile_cursor"].get("complete") is True:
            return ledger
    raise AssertionError("owner quota reconcile did not complete")


def _finalize_commit(committer: CuratorBatchCommitter, now: datetime) -> CuratorBatchCommit:
    state, lease = committer.state.acquire(reason="daily_finalize", config_revision="curator-config-test",
                                           lease_seconds=600, now=now)
    run_id, lease_id = lease["run_id"], lease["lease_id"]
    stamp = now.isoformat()
    return CuratorBatchCommit(
        run_record=CuratorRunRecord(run_id, lease_id, "succeeded", "daily_finalize", "stub", "stub", stamp, stamp),
        state_commit=CuratorSuccessCommit(
            lease_id=lease_id, run_id=run_id, reason="daily_finalize",
            per_thread_cursors=state.per_thread_cursors,
            last_processed_audit_event_id=state.last_processed_audit_event_id,
            processed_messages=0, processed_audit_events=0, candidate_count=0, daily_event_count=0,
            committed_at=stamp,
        ),
    )


@pytest.mark.parametrize("owner", sorted(_OWNER_HOMES))
def test_recovery_cursor_rewrite_keeps_next_curator_commit_admitted(tmp_path: Path, owner: str) -> None:
    root = _owner_tree(tmp_path, _OWNER_HOMES[owner])
    committer = _committer(root)
    start = datetime.now(timezone.utc)
    cursor_path = root / "memory" / "curator" / "transaction_recovery.json"

    usage_before = owner_logical_usage_bytes(root, exact=True)
    committer.reconcile_transaction_backlog(now=start)
    assert cursor_path.is_file()
    # The cursor stays billed even though it is host state written outside admission.
    assert owner_logical_usage_bytes(root, exact=True) - usage_before == cursor_path.stat().st_size

    ledger = _reconcile(root)
    assert ledger["inode_count"] > 128  # verified-baseline path, as on the live u-1 owner (259)
    first = cursor_path.stat().st_ino

    # Next maintenance pass, one rescan period (300 s + per-owner jitter < 60 s) later, as every hourly tick does.
    committer.reconcile_transaction_backlog(now=start + timedelta(seconds=361))
    assert cursor_path.stat().st_ino != first

    committer.commit(_finalize_commit(committer, start + timedelta(seconds=362)))

    ledger = json.loads((root / ".owner-quota-ledger.json").read_text())
    assert ledger["dirty_since"] is None
    assert ledger["usage_authoritative"] is True
    assert ledger["reconcile_cursor"]["metadata_complete"] is True
    assert ledger["reservations"] == {}
    assert committer.state.load().last_failure_code == ""
