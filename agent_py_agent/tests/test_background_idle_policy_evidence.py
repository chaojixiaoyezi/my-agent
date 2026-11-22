"""真调度与业务目录来源必须分片完成且保持准确的线程责任。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_idle_policy_evidence import (
    IdlePolicyEvidenceCache,
    idle_policy_evidence,
)
from agent_py_agent.agent.conversation.business_spaces import BusinessSpaceService
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository


def _fixture(tmp_path):
    root = tmp_path / "owner"
    scheduler = root / "data" / "scheduler"
    home = SimpleNamespace(owner_home_dir=root, owner_scheduler_dir=scheduler, owner_provider="local",
                           owner_kind="main", owner_id="local/main")
    repo = SchedulerRepository(scheduler, owner_provider="local", owner_kind="main", owner_id="local/main")
    catalog = BusinessSpaceService(root, owner_id=home.owner_id, enabled=True)
    host = SimpleNamespace(home_paths=home, scheduler_repository=repo, business_spaces_catalog=catalog)
    return host, repo, catalog


def _publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".replacement")
    temp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def _thread(key="subject", *, title=""):
    return SimpleNamespace(thread_id=key, owner_id="local/main", title=title)


def _settle(host, thread, *, fresh_host=False):
    for index in range(200):
        try:
            active_host = SimpleNamespace(**vars(host)) if fresh_host else host
            return idle_policy_evidence(active_host, thread), index
        except ValueError as error:
            if str(error) != "idle_policy_scan_pending":
                raise
    pytest.fail("stable source did not make bounded progress")


def _large_sources(repo, catalog):
    first = repo.create_job(SchedulerJobCreateRequest(
        name="监控", prompt="核验" * 450, thread_id="busy", source_task_id="producer",
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1_000, "timezone": "UTC"},
        source_request_id="test:idle-policy", now=900,
    ))
    state = json.loads(repo.store_path.read_bytes())
    job = next(iter(state["jobs"].values()))
    for index in range(145):
        key = f"job_fixture{index:05}"
        state["jobs"][key] = dict(job, job_id=key, thread_id=f"other-{index}")
    _publish(repo.store_path, state)
    data = {"schema_version": "business-catalog.v1", "owner_id": catalog.owner_id, "revision": 2,
            "spaces": {}, "bindings": {}, "assets": {}, "receipts": {
                f"{i:064x}": {"fingerprint": f"{i:064x}", "result": {"result": "已投递" * 120}}
                for i in range(280)},
            "subscriptions": {"sub-id": {"owner_id": catalog.owner_id, "subscription_id": "sub-id",
                                         "revision": 1, "state": "active", "agent_id": "legacy-agent"}}}
    catalog._validate_catalog(data)
    _publish(catalog.state_path, data)
    assert repo.store_path.stat().st_size > 256 * 1024
    assert catalog.state_path.stat().st_size > 256 * 1024
    return first, state


def test_large_canonical_policy_eventually_proves_unrelated_thread_and_reuses_current_version(tmp_path):
    host, repo, catalog = _fixture(tmp_path)
    _, state = _large_sources(repo, catalog)
    host.idle_policy_evidence_cache = IdlePolicyEvidenceCache()
    (stamps, used_catalog, version), pending_calls = _settle(host, _thread(), fresh_host=True)
    assert pending_calls > 1
    assert used_catalog is catalog and version == catalog.reference_source_identity()
    assert dict(stamps)[repo.store_path][-1] == repo.store_path.stat().st_size
    assert _settle(host, _thread("second-unrelated"))[1] == 0
    with pytest.raises(ValueError, match="idle_scheduler_job_outstanding"):
        idle_policy_evidence(host, _thread("busy"))
    with pytest.raises(ValueError, match="idle_subscription_obligation_or_unknown"):
        idle_policy_evidence(host, _thread("subject", title="legacy-agent"))

    state["jobs"]["job_fixture00000"]["source_thread_id"] = "subject"
    _publish(repo.store_path, state)
    with pytest.raises(ValueError, match="idle_policy_scan_pending"):
        idle_policy_evidence(host, _thread())
    with pytest.raises(ValueError, match="idle_scheduler_job_outstanding"):
        _settle(host, _thread())


def test_pending_monitor_is_scoped_and_unknown_journal_blocks(tmp_path):
    host, _, _ = _fixture(tmp_path)
    path = host.home_paths.owner_home_dir / "data" / "business_v13" / "monitor_rules.json"
    data = {"schema_version": "business-v13.v1", "owner_id": host.home_paths.owner_id,
            "collection": "monitor_rules", "revision": 1, "receipts": {},
            "records": {"monitor": {"_scheduler_pending": {"agent_id": "subject"}}}}
    _publish(path, data)
    _settle(host, _thread("unrelated"))
    with pytest.raises(ValueError, match="idle_monitor_policy_publication_pending"):
        idle_policy_evidence(host, _thread())
    journal = path.parent / ".transaction.json"
    _publish(journal, {"states": {}})
    with pytest.raises(ValueError, match="idle_monitor_policy_publication_pending"):
        _settle(host, _thread("unrelated"))


def test_active_run_holds_paused_job_target_and_invalid_job_blocks_unknown(tmp_path):
    host, repo, catalog = _fixture(tmp_path)
    _, state = _large_sources(repo, catalog)
    target = "job_fixture00000"
    state["jobs"][target]["status"] = "paused"
    state["runs"]["srun_pending"] = {"owner": repo.owner, "status": "queued", "job_id": target}
    _publish(repo.store_path, state)
    with pytest.raises(ValueError, match="idle_scheduler_run_outstanding"):
        _settle(host, _thread("other-0"))
    _settle(host, _thread())
    state["jobs"]["job_fixture00000"]["status"] = "unknown"
    _publish(repo.store_path, state)
    with pytest.raises(ValueError, match="idle_scheduler_job_unknown"):
        _settle(host, _thread())


def test_large_receipt_history_does_not_retain_decoded_bodies_across_pages(tmp_path):
    host, _, catalog = _fixture(tmp_path)
    marker = "private-receipt-body-that-must-not-be-cached-"
    data = {"schema_version": "business-catalog.v1", "owner_id": catalog.owner_id,
            "revision": 1, "spaces": {}, "bindings": {}, "assets": {},
            "receipts": {f"{index:064x}": {"fingerprint": f"{index:064x}",
                      "result": {"text": marker * 1100}} for index in range(40)}}
    catalog._validate_catalog(data)
    _publish(catalog.state_path, data)
    assert catalog.state_path.stat().st_size > 1024 * 1024
    cache = IdlePolicyEvidenceCache()
    observed_receipt_pages = 0
    for _ in range(100):
        current = SimpleNamespace(**vars(host), idle_policy_evidence_cache=cache)
        try:
            idle_policy_evidence(current, _thread())
        except ValueError as error:
            assert str(error) == "idle_policy_scan_pending"
        else:
            break
        scan = cache.scans[catalog.state_path, catalog.owner_id]
        if scan.section == "receipts":
            observed_receipt_pages += 1
        retained = json.dumps({"header": scan.header, "joins": scan.joins, "blocking": scan.blocking,
                               "aliases": scan.aliases}, default=list)
        assert marker not in retained and len(retained.encode()) < 4096
        assert not hasattr(scan, "rows")
    else:
        pytest.fail("large receipt history never completed")
    assert observed_receipt_pages >= 2
