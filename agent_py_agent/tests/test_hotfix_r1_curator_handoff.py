"""策展交接证明发布后，迟到积压批次保留原待办代次和源游标。"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.tests.test_clfix_curator_daily_finalize_progress import _daily_case


@pytest.mark.parametrize("handoff", [False, True])
def test_curator_backlog_commit_respects_durable_restart_proof(tmp_path, monkeypatch, handoff):
    service, backend, _, _, _ = _daily_case(tmp_path, 0)
    service.config = replace(service.config, batch_message_limit=1)
    now = datetime.now(timezone.utc)
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / f"{now.date()}.jsonl").write_text("".join(json.dumps({
        "event_id": event, "created_at": now.isoformat(),
    }) + "\n" for event in ("audit-first", "audit-tail")), encoding="utf-8")
    reason = "daily_finalize"
    service.request(reason)
    store = service.state_store
    control = BackgroundShutdown()
    ready, allow_commit = Event(), Event()
    commit_batch = service._commit_batch

    def commit_after_proof(context, batch, extraction, **kwargs):
        assert batch.date_backlog or batch.audit_scan_partial
        assert [event.event_id for event in batch.audit_events] == ["audit-first"]
        ready.set()
        assert allow_commit.wait(5)
        return commit_batch(context, batch, extraction, **kwargs)

    monkeypatch.setattr(service, "_commit_batch", commit_after_proof)

    def run_scheduled():
        with control.observe_curator("curator-owner", store):
            return service.run(reason=reason, now=now, scheduled=True)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(run_scheduled)
        control.bind(SimpleNamespace(_curator_inflight={"curator-owner": future}))
        try:
            assert ready.wait(5)
            original = store.restart_lease_snapshot()
            generation = original.pending_reason_generations[reason]
            if handoff:
                blockers = control.pause_for_restart(deadline=time.monotonic())
                proof, = control.prepare_restart_resume(blockers, process_identity=build_process_identity())
                assert proof["curator_lease_id"] == original.active_lease["lease_id"]
                assert proof["curator_run_id"] == original.active_lease["run_id"]
                assert proof["pending_generation"] == generation
                control.stop()
        finally:
            allow_commit.set()
        result = future.result(timeout=5)

    current = store.load()
    assert backend.seen == [["audit-first"]]
    assert current.pending_reasons == original.pending_reasons
    if handoff:
        assert result.status == "not_due"
        assert current.pending_reason_generations == original.pending_reason_generations
        assert current.last_processed_audit_event_id == original.last_processed_audit_event_id
        assert current.per_thread_cursors == original.per_thread_cursors
        assert current.active_lease["lease_id"] == original.active_lease["lease_id"]
    else:
        assert result.status == "succeeded"
        assert current.pending_reason_generations[reason] == generation + 1
        assert current.last_processed_audit_event_id == "audit-first"
