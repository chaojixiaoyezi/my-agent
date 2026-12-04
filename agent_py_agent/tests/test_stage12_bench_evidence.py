"""核对验收判据。真实数据规模和 release gate 由独立生产副本实验验证。"""
from __future__ import annotations

import json
from collections import Counter
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_scheduler_service import _setup

from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.service import SchedulerService


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    return import_module("bench_stage12_real"), import_module("stage12_bench.evidence")


@pytest.mark.parametrize("policy", ["coalesce", "backlog"])
def test_long_work_requires_one_success_on_each_due_slot(harness, tmp_path, policy):
    _, evidence = harness
    slots = (1000, 1600)
    first = dict(run_id="first", trigger="due", scheduled_for=1000, created_at=1000,
                 status="done", started_at=1001, ended_at=1661)
    issues = Counter()
    evidence._report_slots(tmp_path, "o", "j", slots, [first], policy, {}, issues)
    assert issues == {"missing_or_duplicate_successful_slot": 1}

    second = dict(first, run_id="second", scheduled_for=1600, created_at=1661,
                  started_at=1662, ended_at=2322)
    issues.clear()
    evidence._report_slots(tmp_path, "o", "j", slots, [first, second], policy, {}, issues)
    assert not issues

    evidence._report_slots(tmp_path, "o", "j", slots, [first, dict(second, scheduled_for=1599)], policy, {}, issues)
    assert issues == {"unexpected_scheduler_terminal": 1, "missing_or_duplicate_successful_slot": 1}


def test_skip_uses_terminal_transaction_watermark_before_misfire(harness, tmp_path, monkeypatch):
    _, evidence = harness
    store, thread, repo = _setup(tmp_path)
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="singleflight", prompt="measure", thread_id=thread.thread_id, now=900,
        schedule={"kind": "every", "anchor_at": 1000, "every_seconds": 600, "timezone": "UTC"},
    ))
    service = SchedulerService(repo, conversation_store=store,
                               cancel_retry_config_provider=lambda: SimpleNamespace(
                                   scheduler_interval_overlap_policy="skip"))
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    claim = service.claim_wake(wake, now=1001).claim
    repo.mark_run_running(claim.run_id, claim.claim_id, now=1001)
    service.finish(claim, status="done", now=1661)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors
    agent = SimpleNamespace(scheduler_repository=repo, home_paths=SimpleNamespace(owner_id="owner"))
    slots = (1000, 1600)
    job_id = job["job_id"]
    jobs = [dict(job_id=job_id, seconds=660)]
    issues = Counter()
    evidence._report_slots(tmp_path, "owner", job_id, slots, rows, "skip", {}, issues)
    assert issues == {"overlap_skip_unverified": 1}

    proofs = {}
    monkeypatch.setattr(evidence, "time", SimpleNamespace(time=lambda: 1690))
    evidence.observe_skipped_slots(tmp_path, agent, jobs, slots, 600, proofs)
    evidence.observe_skipped_slots(tmp_path, agent, jobs, slots, 600, proofs)
    proof, = proofs.values()
    assert (proof["last_run_at"], proof["next_run_at"]) == (1661, 2200)
    issues.clear()
    evidence._report_slots(tmp_path, "owner", job_id, slots, rows, "skip", proofs, issues)
    assert not issues

    monkeypatch.setattr(evidence, "time", SimpleNamespace(time=lambda: 1901))
    proofs.clear()
    evidence.observe_skipped_slots(tmp_path, agent, jobs, slots, 600, proofs)
    assert not proofs


@pytest.mark.parametrize("blocked", [{"items": 0}, {"items": 10, "deferred_reason": "busy"}])
def test_maintenance_requires_each_owner_to_report_real_work_in_expected_lanes(harness, tmp_path, blocked):
    bench, evidence = harness
    for owner in bench.OWNERS:
        home = tmp_path / owner
        marker = home / "data/maintenance.json"
        marker.parent.mkdir(parents=True)
        lanes = {lane: {"items": 12} for lane in evidence.EXPECTED_STORAGE_LANES}
        if owner == bench.FEISHU_OWNER:
            lanes["local_events"] = blocked
        marker.write_text(json.dumps(dict(
            schema_version="owner-maintenance.v1", last_attempt_at=12000, last_applied_at=12000,
            apply_outcome="applied", retention_decision_epoch=5, maintenance_epoch=7,
            storage_maintenance={"maintenance_epoch": 6, "lane_reports": lanes},
        )))
        agent = SimpleNamespace(home_paths=SimpleNamespace(owner_id=owner, owner_home_dir=home))
        expected = evidence.EXPECTED_STORAGE_LANES
        if owner == bench.FEISHU_OWNER:
            expected = expected - {"local_events"}
        assert evidence.report_maintenance(tmp_path, agent, 11000) == expected


def test_missing_family_in_either_clone_revokes_full_eligibility(harness, tmp_path, monkeypatch):
    bench, _ = harness
    required = set(bench.DATA) - {"runtime.db-wal"}
    for workspace in ("one", "two"):
        root = f"workspace/runtime/workspaces/{workspace}"
        required.update({f"{root}/local_store/local.db", f"{root}/local_store/files", f"{root}/conversations"})
    for path in required:
        (tmp_path / path).mkdir(parents=True, exist_ok=True)
    for db in tmp_path.glob("workspace/runtime/workspaces/*/local_store/local.db"):
        db.rmdir()
        db.touch()
    monkeypatch.setattr(bench, "source_coverage", lambda _: (
        {"verified": True, "scale": 1}, {Path(path) for path in required},
    ))
    snapshots = {owner: sorted(required) for owner in bench.OWNERS}
    report = bench.coverage_plan(tmp_path, snapshots, preflight=False, rounds=2, deferred=())
    assert report["eligible_for_full_gate"]
    snapshots[bench.FEISHU_OWNER].remove("runs")
    report = bench.coverage_plan(tmp_path, snapshots, preflight=False, rounds=2, deferred=())
    assert not report["eligible_for_full_gate"]
    assert report["missing_cloned_families"][bench.FEISHU_OWNER] == ["runs"]
    assert "runs" in report["observed_workload_file_families"]["local/main"]
    assert "runs" not in report["observed_workload_file_families"][bench.FEISHU_OWNER]
