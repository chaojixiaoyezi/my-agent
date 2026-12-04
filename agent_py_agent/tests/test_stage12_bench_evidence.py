"""核对验收判据。真实数据规模和 release gate 由独立生产副本实验验证。"""
from __future__ import annotations

import json
import os
import sys
import time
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


@pytest.fixture
def operational_sources(harness, tmp_path):
    bench, evidence = harness
    facts = dict(pid=9, returncode=0, stop_requested=True, forced=False)
    gateway_log = tmp_path / "gateway.log"
    gateway_log.write_text(
        "[gateway-run] status=starting pid=9\n"
        "[gateway-run] status=running pid=9 inflight_limits=user:128/global:500 http_port=62670\n"
        "[gateway-run] status=stopped pid=9 reason=received SIGTERM drain_complete=true "
        "interrupted_model_calls=0 surviving_background_sessions=0\n"
    )
    (tmp_path / "client.stderr.log").touch()
    bench.emit(tmp_path, "gateway_ready", dict(pid=9))
    bench.emit(tmp_path, "tui_status", dict(ok=True))
    bench.emit(tmp_path, "feishu_status", dict(delivered=True, http_status=200))
    for client in ("tui", "feishu", "feishu_callback"):
        bench.emit(tmp_path, "client_http", dict(client=client, http_status=200))
    bench.emit(tmp_path, "feishu_adapter_exit", dict(ok=True, status="exited"))
    bench.emit(tmp_path, "gateway_exit", facts)
    return bench, evidence, facts


def test_operational_audit_retains_real_gateway_and_client_faults_after_clean_stop(tmp_path, operational_sources):
    bench, evidence, facts = operational_sources
    # 来自 600 秒与修正后 300 秒原生 Gateway 的故障格式，省略与分类无关的正文。
    with (tmp_path / "gateway.log").open("a") as log:
        log.write(
            '[gateway-loop-error] {"context":"gateway_input_reconcile.iteration",'
            '"error_type":"GatewayInputReconcileUnsettledError","recoverable":true}\n'
            '[gateway-side-effect-error] {"context":"gateway.side_effect.archive_gateway_terminal_marker",'
            '"error_type":"BlockingIOError","recoverable":true}\n'
            "SCHEDULER_TICK_HELD phase=dispatch reason_code=SCHEDULER_STORE_BUSY "
            "error_type=SchedulerStoreBusyError source=scheduler_store_leaf next_retry_s=1.0\n"
            "COLLABORATION_INDEX_UNAVAILABLE error_type=BlockingIOError\n"
        )
    (tmp_path / "client.stderr.log").write_text("Traceback (most recent call last):\n")
    bench.emit(tmp_path, "client_http", dict(client="tui", http_status=503))
    bench.emit(tmp_path, "client_http", dict(client="tui", http_status=200))
    bench.emit(tmp_path, "scheduler_terminal", dict(owner="local/main", status="failed", error_code="TOOL_CONFLICT"))
    report = evidence.report_operational_audit(tmp_path, facts, client_capture_closed=True)
    assert report["verified"] and not report["clean"]
    ledger = [json.loads(line) for line in (tmp_path / report["ledger"]).read_text().splitlines()]
    assert [row["issue"] for row in ledger] == [
        "gateway-loop-error", "gateway-side-effect-error", "SCHEDULER_TICK_HELD",
        "COLLABORATION_INDEX_UNAVAILABLE", "uncaught_exception", "client_http", "scheduler_terminal",
    ]
    assert ledger[0]["source"] == "gateway.log" and ledger[0]["line"] == 4
    assert ledger[-2]["http_status"] == 503
    assert ledger[-1]["error_code"] == "TOOL_CONFLICT"


def test_operational_audit_does_not_treat_lifecycle_or_payload_text_as_fault(tmp_path, operational_sources):
    bench, evidence, facts = operational_sources
    with (tmp_path / "gateway.log").open("a") as log:
        log.write('SCHEDULER_STAGE_SLOW stage=claim outcome=lease_acquired\n'
                  '[gateway-owner-maintenance] {"failed":0,"ran":2}\n'
                  '[gateway-reply] {"status":"done","content":"ERROR status=FAILED HTTP/1.1 503 BUSY"}\n'
                  'ERROR is one word used in the displayed content\n'
                  'CLIENT_VISIBLE status=completed message=ordinary status=FAILED reason=BUSY\n')
    bench.emit(tmp_path, "scheduler_terminal", dict(owner="local/main", status="cancelled", error_code="job_paused"))
    report = evidence.report_operational_audit(tmp_path, facts, client_capture_closed=True)
    assert report["verified"] and report["clean"]
    assert (tmp_path / report["ledger"]).read_text() == ""


def test_operational_audit_blocks_missing_source_wrong_exit_and_truncated_gateway_log(tmp_path, operational_sources):
    _, evidence, facts = operational_sources
    (tmp_path / "client.stderr.log").unlink()
    with (tmp_path / "gateway.log").open("a") as log:
        log.write("shutdown trace cut off")
    report = evidence.report_operational_audit(
        tmp_path, dict(facts, pid=10, forced=True, returncode=-9), client_capture_closed=False,
    )
    assert not report["verified"] and not report["clean"]
    assert report["coverage_issues"] == [
        "gateway.log:truncated_line:4", "client.stderr.log:unreadable:FileNotFoundError",
        "gateway_process_clean_exit_unverified", "gateway_lifecycle_or_drain_unverified",
        "client_or_gateway_receipts_incomplete",
    ]


def test_operational_audit_records_adapter_stop_and_unfinished_gateway_drain(tmp_path, operational_sources):
    bench, evidence, facts = operational_sources
    log = tmp_path / "gateway.log"
    log.write_text(log.read_text().replace("drain_complete=true", "drain_complete=false"))
    (tmp_path / "client.stderr.log").write_text("停止飞书运输失败 error_type=BlockingIOError\n")
    bench.emit(tmp_path, "feishu_adapter_exit", dict(ok=False, status="exit_unconfirmed",
               error_code="CHANNEL_ADAPTER_STOP_FAILED"))
    report = evidence.report_operational_audit(tmp_path, facts, client_capture_closed=True)
    assert not report["clean"]
    assert report["fault_counts"] == {
        "gateway_drain_failed": 1, "feishu_transport_error": 1, "feishu_adapter_exit": 1,
    }


@pytest.mark.parametrize("policy", ["coalesce", "backlog"])
@pytest.mark.parametrize("period", [300, 600])
def test_long_work_requires_one_success_on_each_due_slot(harness, tmp_path, policy, period):
    _, evidence = harness
    first_at, second_at = 1000, 1000 + period
    slots = (first_at, second_at)
    first = dict(run_id="first", trigger="due", scheduled_for=1000, created_at=1000,
                 status="done", started_at=1001, ended_at=second_at + 61)
    issues = Counter()
    evidence._report_slots(tmp_path, "o", "j", slots, [first], policy, {}, issues)
    assert issues == {"missing_or_duplicate_successful_slot": 1}

    second = dict(first, run_id="second", scheduled_for=second_at, created_at=second_at + 61,
                  started_at=second_at + 62, ended_at=second_at + period + 122)
    issues.clear()
    evidence._report_slots(tmp_path, "o", "j", slots, [first, second], policy, {}, issues)
    assert not issues

    evidence._report_slots(
        tmp_path, "o", "j", slots, [first, dict(second, scheduled_for=second_at - 1)], policy, {}, issues,
    )
    assert issues == {"unexpected_scheduler_terminal": 1, "missing_or_duplicate_successful_slot": 1}


def test_benchmark_period_profiles_keep_thirty_jobs_and_three_overruns(harness):
    bench, _ = harness
    driver = import_module("stage12_bench.driver")
    assert bench.DEFAULT_PERIOD_SECONDS == 300
    with_two_long = driver.monitor_durations(300, preflight=False, long_jobs=2)
    with_one_long = driver.monitor_durations(300, preflight=False, long_jobs=1)
    assert len(with_two_long) == len(with_one_long) == 15
    durations = with_two_long + with_one_long
    assert sorted(value for value in durations if value > 300) == [330, 345, 360]
    ordinary = [value for value in durations if value < 300]
    assert len(ordinary) == 27
    assert min(ordinary) == 65 and max(ordinary) == 155
    legacy = driver.monitor_durations(600, preflight=False, long_jobs=2)
    assert legacy[:2] == (660, 660)
    assert set(legacy[2:]) == {120, 180, 300}


@pytest.mark.parametrize("period", [300, 600])
def test_skip_uses_terminal_transaction_watermark_before_misfire(harness, tmp_path, monkeypatch, period):
    _, evidence = harness
    store, thread, repo = _setup(tmp_path)
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="singleflight", prompt="measure", thread_id=thread.thread_id, now=900,
        schedule={"kind": "every", "anchor_at": 1000, "every_seconds": period, "timezone": "UTC"},
    ))
    service = SchedulerService(repo, conversation_store=store,
                               cancel_retry_config_provider=lambda: SimpleNamespace(
                                   scheduler_interval_overlap_policy="skip"))
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    claim = service.claim_wake(wake, now=1001).claim
    repo.mark_run_running(claim.run_id, claim.claim_id, now=1001)
    second_at = 1000 + period
    service.finish(claim, status="done", now=second_at + 61)
    rows, errors = repo.history(job_id=job["job_id"])
    assert not errors
    agent = SimpleNamespace(scheduler_repository=repo, home_paths=SimpleNamespace(owner_id="owner"))
    slots = (1000, second_at)
    job_id = job["job_id"]
    jobs = [dict(job_id=job_id, seconds=period + 60)]
    issues = Counter()
    evidence._report_slots(tmp_path, "owner", job_id, slots, rows, "skip", {}, issues)
    assert issues == {"overlap_skip_unverified": 1}

    proofs = {}
    monkeypatch.setattr(evidence, "time", SimpleNamespace(time=lambda: second_at + 90))
    evidence.observe_skipped_slots(tmp_path, agent, jobs, slots, period, proofs)
    evidence.observe_skipped_slots(tmp_path, agent, jobs, slots, period, proofs)
    proof, = proofs.values()
    assert (proof["last_run_at"], proof["next_run_at"]) == (second_at + 61, second_at + period)
    issues.clear()
    evidence._report_slots(tmp_path, "owner", job_id, slots, rows, "skip", proofs, issues)
    assert not issues

    monkeypatch.setattr(evidence, "time", SimpleNamespace(time=lambda: second_at + job["misfire_grace_seconds"] + 1))
    proofs.clear()
    evidence.observe_skipped_slots(tmp_path, agent, jobs, slots, period, proofs)
    assert not proofs


def owner_maintenance_fixture(evidence, lab, owner):
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("维护采样需要原生 no-follow 目录句柄")
    home = lab / "home"
    owner_home = home / "owners" / owner
    marker = owner_home / "data/maintenance.json"
    marker.parent.mkdir(parents=True)
    agent = SimpleNamespace(home_paths=SimpleNamespace(root=home, owner_id=owner, owner_home_dir=owner_home))
    started = time.time() - 30
    observer = evidence.MaintenanceEvidence(lab, agent, started - 30)

    def publish(epoch, lanes, *, decision=1, owner_id=owner, aged_at=None, pass_started=None):
        marker.write_text(json.dumps(dict(
            schema_version="owner-maintenance.v1", schema_generation=1,
            last_attempt_at=started if aged_at is None else aged_at, last_applied_at=started, apply_outcome="applied",
            retention_decision_epoch=decision, maintenance_epoch=epoch, owner_id=owner_id,
            storage_maintenance=dict(schema_generation=1, maintenance_epoch=epoch, lane_reports=lanes,
                                     pass_started_at=started if pass_started is None else pass_started),
        )))
        observer.observe()

    return observer, publish


@pytest.mark.parametrize("blocked", [
    {"items": 100, "deleted_items": 0},
    {"items": 10, "deleted_items": 4, "deferred_reason": "busy"},
    {"items": 10, "deleted_items": 4, "errors": [{"code": "WRITE_FAILED"}]},
    {"items": 10, "deleted_items": 4, "deferred_reason": "offline_vacuum_required"},
    {"items": 10, "deleted_items": 0, "deferred_reason": "offline_vacuum_required",
     "freed_bytes": 0, "skipped": {"vacuum_deferred": 1}},
])
def test_maintenance_discovery_busy_errors_or_untyped_deferral_do_not_prove_work(harness, tmp_path, blocked):
    bench, evidence = harness
    tui, tui_publish = owner_maintenance_fixture(evidence, tmp_path, bench.OWNERS[0])
    feishu, feishu_publish = owner_maintenance_fixture(evidence, tmp_path, bench.FEISHU_OWNER)
    tui_publish(5, {"local_events": {"deleted_items": 16, "cycle_generation": 3}})
    feishu_publish(5, {"local_events": blocked})
    assert tui.report()["verified_lanes"] == {"local_events"}
    assert feishu.report()["verified_lanes"] == set()


def test_maintenance_preserves_committed_slices_and_reports_separate_offline_obligation(harness, tmp_path):
    bench, evidence = harness
    observer, publish = owner_maintenance_fixture(evidence, tmp_path, bench.OWNERS[0])
    publish(5, {"runtime_history": {"slimmed": 3}, "session_task_payloads": {"deleted_items": 1}})
    publish(6, {"conversation_messages": {"deleted_items": 2}, "subagents": {"deleted_items": 1}})
    publish(7, {"local_events": {"items": 1, "deleted_items": 16, "cycle_generation": 2,
                                  "complete": False, "deferred_reason": "budget_exhausted"}})
    publish(8, {"local_events": {"items": 1, "deleted_items": 0, "cycle_generation": 2,
                                  "complete": False, "deferred_reason": "offline_vacuum_required",
                                  "skipped": {"vacuum_deferred": 1}, "freed_bytes": 0}})
    publish(9, {})
    assert observer.report() == {"verified_lanes": evidence.EXPECTED_STORAGE_LANES,
                                 "physical_reclamation": "offline_vacuum_required"}


def test_maintenance_physical_cycle_requires_native_boundary_in_observed_generation(harness, tmp_path):
    bench, evidence = harness
    observer, publish = owner_maintenance_fixture(evidence, tmp_path, bench.OWNERS[0])
    publish(5, {"local_events": {"deleted_items": 16, "cycle_generation": 0}})
    assert observer.report()["physical_reclamation"] == "unverified"
    publish(6, {"local_events": {"deleted_items": 0, "cycle_generation": 1, "complete": True}})
    assert observer.report()["physical_reclamation"] == "cycle_complete"
    publish(7, {"local_events": {"deleted_items": 1, "cycle_generation": 1}}, decision=7)
    assert observer.report()["physical_reclamation"] == "unverified"


def test_maintenance_new_generation_foreign_receipt_and_stale_epochs_cannot_supplement_proofs(harness, tmp_path):
    bench, evidence = harness
    observer, publish = owner_maintenance_fixture(evidence, tmp_path, bench.OWNERS[0])
    publish(6, {"runtime_history": {"deleted_events": 12}})
    publish(7, {"local_events": {"deleted_items": 1}}, decision=7)
    assert observer.report()["verified_lanes"] == {"local_events"}
    publish(8, {"runtime_history": {"deleted_events": 12}}, decision=7, aged_at=1)
    assert observer.report()["verified_lanes"] == set()
    publish(6, {"runtime_history": {"deleted_events": 12}})
    assert observer.report()["verified_lanes"] == set()
    publish(9, {"runtime_history": {"deleted_events": 12}}, decision=7, owner_id=bench.FEISHU_OWNER)
    assert observer.report()["verified_lanes"] == set()
    assert observer.source_issue == "maintenance_receipt_owner_mismatch"


def test_maintenance_refuses_linked_foreign_root(harness, tmp_path):
    bench, evidence = harness
    observer, _ = owner_maintenance_fixture(evidence, tmp_path, bench.OWNERS[0])
    _, publish = owner_maintenance_fixture(evidence, tmp_path, bench.FEISHU_OWNER)
    publish(5, {"local_events": {"deleted_items": 16}})
    root = tmp_path / "home/owners"
    (root / "local/main").rename(root / "local/other")
    (root / "local/main").symlink_to(root / bench.FEISHU_OWNER, target_is_directory=True)
    observer.observe()
    assert observer.report()["verified_lanes"] == set()


def test_missing_source_family_in_either_owner_revokes_full_eligibility(harness, tmp_path, monkeypatch):
    bench, _ = harness
    monkeypatch.setattr(bench, "LAB_ROOT", tmp_path)
    owners = bench.OWNERS
    source, feishu_source = (tmp_path / "owners" / owner for owner in owners)
    required = set(bench.DATA) - {"runtime.db-wal"}
    for workspace in ("one", "two"):
        root = f"workspace/runtime/workspaces/{workspace}"
        required.update({f"{root}/local_store/local.db", f"{root}/local_store/files", f"{root}/conversations"})
    for owner_root in (source, feishu_source):
        for path in required:
            if path.endswith("/local.db"):
                target = owner_root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            else:
                (owner_root / path).mkdir(parents=True, exist_ok=True)
    manifest = tmp_path / "prod-scale-manifest.json"
    payload = dict(schema="prod_scale_sealed_capture.v1", status="published", scale=1, omitted_family_paths=[],
                   owners=[f"owners/{owner}" for owner in owners],
                   shards=[dict(path=f"owners/{owner}/{path}", logical_bytes=1) for owner in owners for path in required])
    manifest.write_text(json.dumps(payload))
    snapshots = {owner: sorted(required) for owner in owners}
    kwargs = dict(preflight=False, rounds=2, deferred=())
    report = bench.coverage_plan(source, snapshots, **kwargs)
    assert not report["eligible_for_full_gate"]
    report = bench.coverage_plan(source, snapshots, feishu_source=feishu_source, **kwargs)
    assert report["eligible_for_full_gate"]
    assert report["source_provenance"][bench.FEISHU_OWNER]["scope"] == f"owners/{bench.FEISHU_OWNER}"
    assert report["independent_source_owners_verified"]
    expected = report["source_provenance"]
    manifest.write_text(json.dumps(payload, indent=2))
    report = bench.coverage_plan(source, snapshots, feishu_source=feishu_source, expected_provenance=expected, **kwargs)
    assert not report["eligible_for_full_gate"]
    assert report["source_owner_pair_issues"] == ["source_manifest_changed_during_cloning"]

    snapshots[bench.FEISHU_OWNER].remove("runs")
    report = bench.coverage_plan(source, snapshots, feishu_source=feishu_source, **kwargs)
    assert not report["eligible_for_full_gate"]
    assert report["missing_cloned_families"][bench.FEISHU_OWNER] == ["runs"]
    assert "runs" in report["observed_workload_file_families"]["local/main"]
    assert "runs" not in report["observed_workload_file_families"][bench.FEISHU_OWNER]


def test_benchmark_rebinds_fts_after_second_clone(harness, tmp_path):
    import shutil
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.local_storage.store import LocalStore

    bench, _ = harness
    source, clone = tmp_path / "source", tmp_path / "cloned"
    store = LocalStore(source / "local.db")
    for identifier in ("one", "two", "three"):
        store.upsert_record(source_type="memory", source_id=identifier, record_id=identifier,
                            title=identifier, content=f"searchable {identifier}")
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    with closing(sqlite3.connect(store.db_path)) as conn:
        old = conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone()
    shutil.copytree(source, clone, ignore=shutil.ignore_patterns("*.lock", "*-shm"))
    assert (clone / "local.db").stat().st_ino != store.db_path.stat().st_ino
    report = bench.rebind_localstore_clone(source, clone)
    assert report["status"] == "adopted"
    assert report["copied_documents"] == old[3]
    assert report["resume_phase"] == "copy"
    reopened = LocalStore(clone / "local.db")
    with closing(sqlite3.connect(reopened.db_path)) as conn:
        new = conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone()
        paths = conn.execute("SELECT path FROM maintenance_fts_docs").fetchall()
    assert new[0] == old[0] and new[2:] == old[2:]
    assert json.loads(new[1]) == [reopened.db_path.stat().st_dev, reopened.db_path.stat().st_ino]
    assert all(path.startswith("files/") for (path,) in paths)
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone() == old
    for _ in range(25):
        final = reopened.rebuild_fts_step(max_rows=4, max_ms=1000)
        if final["status"] == "complete":
            break
    assert final["status"] == "complete"


@pytest.fixture
def official_fts_capture(harness, tmp_path, monkeypatch, request):
    import shutil
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.local_storage.store import LocalStore
    from scripts.prod_scale_fixture.build import capture_sealed_shards
    from scripts.prod_scale_fixture.databases import checkpoint

    bench, _ = harness
    monkeypatch.setattr(bench, "LAB_ROOT", tmp_path)
    origin, sealed, clone = (tmp_path / name for name in ("origin", "sealed", "cloned"))
    owner, keep_wal = getattr(request, "param", ("owners/local/main", False))
    relative = Path(owner) / "data/local_store"
    store = LocalStore(origin / relative / "local.db")
    for identifier in ("first", "second", "third"):
        store.upsert_record(source_type="memory", source_id=identifier, record_id=identifier,
                            title=identifier, content=f"searchable {identifier}")
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    checkpoint(store.db_path)
    if keep_wal:
        if sys.platform != "darwin":
            pytest.skip("已有 WAL 的规范重放使用 APFS 写时复制")
        writer = sqlite3.connect(store.db_path)
        request.addfinalizer(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA user_version=701")
        assert store.db_path.with_suffix(".db-wal").stat().st_size > 0
    with closing(sqlite3.connect(store.db_path)) as conn:
        old = conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone()
        old_paths = tuple(row[0] for row in conn.execute("SELECT path FROM maintenance_fts_docs"))
    assert old_paths and all(path.startswith(str(store.files_dir) + "/") for path in old_paths)
    plan = tmp_path / "sealed-plan.json"
    plan.write_text(json.dumps(dict(schema="prod_scale_sealed_shards.v1", source=str(origin), seal="fixture",
                                    shards=[str(relative / leaf) for leaf in ("events.jsonl", "files", "local.db")])))
    result = capture_sealed_shards(
        origin, sealed, plan, owners=(owner,), portable=True, allow_partial=False,
        max_tree_entries=64, shards_per_pass=3, log=lambda _: None,
    )
    assert result["status"] == "published"
    shutil.copytree(sealed / relative, clone)
    latest = sealed / relative / "local.db"
    assert latest.stat().st_ino != store.db_path.stat().st_ino
    return bench, store, sealed / relative, clone, old


@pytest.mark.parametrize("official_fts_capture", [
    ("owners/local/main", False),
    ("owners/local/main", True),
    ("owners/providers/feishu/users/ou_test", False),
    ("owners/providers/feishu/users/ou_test", True),
], indirect=True, ids=["tui-checkpointed", "tui-wal", "feishu-checkpointed", "feishu-wal"])
def test_benchmark_rebinds_official_sealed_fts_from_proved_original(official_fts_capture):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.local_storage.store import LocalStore

    bench, store, source, clone, old = official_fts_capture
    report = bench.rebind_localstore_clone(source, clone)
    assert report["status"] == "adopted" and report["copied_documents"] == old[3]
    assert report["source_binding"] == "sealed_original_checkpoint_bytes"
    with closing(sqlite3.connect(clone / "local.db")) as conn:
        rebound = conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone()
        paths = conn.execute("SELECT path FROM maintenance_fts_docs").fetchall()
    assert rebound[0] == old[0] and rebound[2:] == old[2:]
    target_stat = (clone / "local.db").stat()
    assert json.loads(rebound[1]) == [target_stat.st_dev, target_stat.st_ino]
    assert paths and all(path.startswith("files/") for (path,) in paths)
    for unmodified in (store.db_path, source / "local.db"):
        with closing(sqlite3.connect(unmodified)) as conn:
            assert conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone() == old
    reopened = LocalStore(clone / "local.db")
    for _ in range(25):
        final = reopened.rebuild_fts_step(max_rows=4, max_ms=1000)
        if final["status"] == "complete":
            break
    assert final["status"] == "complete"


def test_benchmark_refuses_same_size_clone_byte_mismatch(official_fts_capture):
    import sqlite3
    from contextlib import closing

    bench, _, source, clone, old = official_fts_capture
    with closing(sqlite3.connect(clone / "local.db")) as conn:
        conn.execute("PRAGMA user_version=7001")
    assert (clone / "local.db").stat().st_size == (source / "local.db").stat().st_size
    with pytest.raises(ValueError, match="BENCH_LOCAL_FTS_SEAL_CLONE_BYTES_MISMATCH"):
        bench.rebind_localstore_clone(source, clone)
    with closing(sqlite3.connect(clone / "local.db")) as conn:
        assert conn.execute("SELECT job_id,identity,cursor,copied FROM maintenance_fts_job").fetchone() == old


def test_benchmark_refuses_missing_original_host_generation(official_fts_capture):
    bench, store, source, clone, _ = official_fts_capture
    modified = store.db_path.stat()
    os.utime(store.db_path, ns=(modified.st_atime_ns, modified.st_mtime_ns - 1_000_000_000))
    with pytest.raises(ValueError, match="BENCH_LOCAL_FTS_SEAL_ORIGIN_GENERATION_MISMATCH"):
        bench.rebind_localstore_clone(source, clone)


def test_benchmark_refuses_modified_manifest_without_matching_capture_receipt(official_fts_capture):
    bench, _, source, clone, _ = official_fts_capture
    manifest = source.parents[4] / "prod-scale-manifest.json"
    data = json.loads(manifest.read_text())
    shard = next(shard for shard in data["shards"] if shard["family"] == "local.db")
    shard["extra_reference"] = "unbound"
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="BENCH_LOCAL_FTS_SEAL_LEAF_UNPROVEN"):
        bench.rebind_localstore_clone(source, clone)


def test_benchmark_defers_active_fts_without_body_snapshot(harness, tmp_path):
    import shutil

    from agent_py_agent.agent.local_storage.store import LocalStore

    bench, _ = harness
    source, clone = tmp_path / "source", tmp_path / "cloned"
    store = LocalStore(source / "local.db")
    store.upsert_record(source_type="memory", source_id="one", record_id="one",
                        title="one", content="searchable")
    store.rebuild_fts_step(max_rows=1, max_ms=1000, start_new=True)
    shutil.copytree(source, clone, ignore=shutil.ignore_patterns("files", "*.lock", "*-shm"))
    assert bench.rebind_localstore_clone(source, clone) == {"status": "deferred_missing_body_snapshot"}


def test_workspace_body_deferral_does_not_cover_owner_localstore(harness, tmp_path, monkeypatch):
    import shutil

    bench, _ = harness
    source, owner = tmp_path / "source", tmp_path / "owner"
    owner.mkdir()
    store = source / "data/local_store"
    store.mkdir(parents=True)
    (store / "local.db").touch()

    def copy(command, *, check):
        shutil.copytree(command[-2], command[-1])

    monkeypatch.setattr(bench.subprocess, "run", copy)
    monkeypatch.setattr(bench, "rebind_localstore_clone", lambda *_: {"status": "deferred_missing_body_snapshot"})
    with pytest.raises(ValueError, match="BENCH_LOCAL_FTS_CLONE_MISSING_BODY_SNAPSHOT"):
        bench.populate_owner(source, owner, tmp_path, bench.OWNERS[0], ("workspace_local_store_files",))


def test_localstore_rebind_rejects_symlinked_source_parent(harness, tmp_path):
    from agent_py_agent.agent.local_storage.store import LocalStore

    bench, _ = harness
    real = tmp_path / "real"
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    source = real / "store"
    target = tmp_path / "store"
    LocalStore(source / "local.db")
    LocalStore(target / "local.db")
    with pytest.raises(OSError):
        bench.rebind_localstore_clone(alias / "store", target)
