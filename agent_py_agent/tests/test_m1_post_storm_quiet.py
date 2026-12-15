"""Synthetic local/main and Feishu owners: a deleted monitor must not keep the gateway busy."""
import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.monitor_attention import queue_monitor_change
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.gateway_loops import _BackgroundThreadLaneSupervisorMixin
from agent_py_agent.tests.test_scheduler_service import _create

BOTH = pytest.mark.parametrize("kind", ("main", "user"), ids=("local-main", "feishu"))


def _owner(tmp_path, kind):
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_plugins=False,
                         my_agent_owner_provider="local" if kind == "main" else "feishu",
                         my_agent_owner_kind=kind, my_agent_owner_id="main" if kind == "main" else "ou_quiet")
    agent = SimpleAgent(config, tmp_path)
    home = agent.home_paths
    assert home.owner_id == ("local/main" if kind == "main" else "providers/feishu/users/ou_quiet")
    thread = agent.conversation_store.threads.get_or_create({
        "channel": "tui" if kind == "main" else "feishu", "channel_conversation_id": "quiet",
        "canonical_user_id": config.my_agent_owner_id, "channel_user_id": config.my_agent_owner_id,
        "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
    })
    repo = agent.scheduler_repository
    service = agent.scheduler_service
    # The gateway installs this callback even on the worker lane, which advances history directly.
    service._gateway_history_repair = repo._advance_history_index_slice
    return agent, repo, service, thread.thread_id


def _drain(service):
    for _ in range(64):
        assert service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 1, limit=16,
                                          direct_history=True) == []
        future = service.round_supervision.future
        if future is not None:
            future.result(timeout=10)
        elif not service.tick_slice_pending():
            return
    pytest.fail("scheduler did not finish its bounded pass")


@BOTH
def test_delete_removes_only_its_own_due_key_and_preserves_notice(tmp_path, kind):
    _, repo, _, thread_id = _owner(tmp_path, kind)
    jobs = []
    for name in ("keep", "remove"):
        job = _create(repo, thread_id, name=name)
        jobs.append(repo.update_job_attention(job["job_id"], lambda row: queue_monitor_change(
            row, 1, "changed", "sample", 902), now=902))
    keep, remove = jobs
    key = remove["job_id"]
    original = json.loads(repo.store_path.read_bytes())
    assert set(original["health_due"]) == {key, keep["job_id"]}
    repo.delete_job(key, expected_version=remove["version"], now=903)
    persisted = json.loads(repo.store_path.read_bytes())
    assert persisted["jobs"][key]["attention"] == original["jobs"][key]["attention"]
    assert persisted["health_due"] == {keep["job_id"]: original["health_due"][keep["job_id"]]}


@BOTH
def test_unconfirmed_archived_cancellation_is_discoverable_once(tmp_path, kind):
    agent, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="cold")
    run, = repo.reserve_due_runs(now=1000)
    current = repo.get_job(job["job_id"])
    deleted = repo.delete_job(job["job_id"], expected_version=current["version"], now=1001)
    assert deleted["cancel_pending_run_ids"] == [run["run_id"]]
    owner = agent.home_paths.owner_home_dir
    assert discovery._has_due_scheduler_fact(owner)
    _drain(service)
    assert not repo.pending_cancellation_runs()
    assert not discovery._has_due_scheduler_fact(owner)


@BOTH
def test_settled_deletions_skip_gateway_lanes_until_real_change(tmp_path, kind, monkeypatch):
    agent, repo, service, thread_id = _owner(tmp_path, kind)
    for n in range(4):
        _create(repo, thread_id, name=f"monitor-{n}")
    queued = repo.reserve_due_runs(now=1000)
    assert len(queued) == 4
    for job in repo.list_jobs()[0]:
        repo.delete_job(job["job_id"], expected_version=job["version"], now=1001)
    original = repo.history_path.read_bytes()
    assert len(original.splitlines()) == 4
    calls = []
    cancel = service.cancellation_handler

    def count(row):
        calls.append(row["run_id"])
        return cancel(row)

    monkeypatch.setattr(service, "cancellation_handler", count)
    _drain(service)
    assert sorted(calls) == sorted(run["run_id"] for run in queued)
    assert not repo.pending_cancellation_runs()
    assert not discovery._has_due_scheduler_fact(agent.home_paths.owner_home_dir)
    # Simulate the next slow attention scan after cancellation changed the generation.
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    service._tick_progress._attention_scan_after = 0
    _drain(service)
    assert service.tick_slice_idle(now=1011)
    scheduler = SimpleNamespace(scheduler_service=service, runtime=SimpleNamespace(agent=agent))
    host = SimpleNamespace(_inflight={}, _shutdown_control=SimpleNamespace(stopping=False))
    for _ in range(40):
        assert _BackgroundThreadLaneSupervisorMixin._submit_scheduler_lane(host, scheduler, 1012)
    assert len(calls) == 4
    assert repo.history_path.read_bytes() == original
    _create(repo, thread_id, name="arrived")
    assert not service.tick_slice_idle(now=1013)
    assert discovery._has_due_scheduler_fact(agent.home_paths.owner_home_dir)


@BOTH
def test_fresh_generation_needs_a_later_trusted_sweep(tmp_path, kind, monkeypatch):
    _, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="coarse")
    repo.delete_job(job["job_id"], expected_version=job["version"], now=1001)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: False)
    _drain(service)
    assert not service.tick_slice_idle(now=1011)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    _drain(service)
    assert not service.tick_slice_idle(now=1012)
    service._tick_progress._attention_scan_after = 0
    _drain(service)
    assert service.tick_slice_idle(now=1013)


@BOTH
@pytest.mark.parametrize("change", ("watchdog", "timer", "history", "attention", "rescan", "asset",
                                    "recovery", "alias", "cleanup", "phase", "separate_clock"))
def test_gateway_proof_does_not_hide_independent_work(tmp_path, kind, change, monkeypatch):
    _, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="idle")
    repo.delete_job(job["job_id"], expected_version=job["version"], now=1001)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    _drain(service)
    assert service.tick_slice_idle(now=1011)
    progress = service._tick_progress
    if change == "watchdog":
        service.round_supervision.future = object()
    elif change == "timer":
        repo._round_check_hint = (repo._claim_store_generation(), 1012)
    elif change == "separate_clock":
        service.round_supervision._generation = repo._claim_store_generation()
        service.round_supervision._next_at = 1012
    elif change == "recovery":
        monkeypatch.setattr(progress, "_has_pending_recovery_intent", lambda repo: True)
    elif change == "alias":
        repo._monitor_aliases_deferred = True
    elif change == "cleanup":
        progress.cancel_retries["srun_test"] = object()
    elif change == "phase":
        progress.after["cancel"] = object()
    elif change == "history":
        progress.history_pending = True
    elif change == "attention":
        progress.attention_request = object()
    elif change == "rescan":
        progress._attention_scan_after = 0
    else:
        monkeypatch.setattr(progress, "_has_pending_asset_batch", lambda repo: True)
    assert not service.tick_slice_idle(now=1012)


@BOTH
def test_real_wake_still_reaches_planner_while_scheduler_is_idle(tmp_path, kind, monkeypatch):
    from agent_py_agent.cli.gateway_loops import _build_background_scheduler

    agent, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="done")
    repo.delete_job(job["job_id"], expected_version=job["version"], now=1001)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    _drain(service)
    planner = _build_background_scheduler(agent, None)
    assert planner.scheduler_service is service
    assert service.tick_slice_idle(now=1011)
    assert not planner.ready_thread_ids(now=1011)
    signal = agent.conversation_store.wakes.raise_signal({
        "thread_id": thread_id, "root_task_id": "input-1", "reason": "session_message",
        "urgency": "normal", "dedupe_key": "new-input", "metadata": {},
    })
    assert planner.ready_thread_ids(now=time.time(), limit=1, deadline=time.monotonic() + 1) == (thread_id,)
    assert agent.conversation_store.wakes.pending_one(signal.wake_signal_id)
    planner.close_gateway_ready_planning()


@BOTH
def test_restart_discovers_waiting_cancel_without_terminal_task_hint(tmp_path, kind):
    agent, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="waiting")
    run = repo.reserve_manual_run(job["job_id"], now=1000)
    now = run["dispatch_after"]
    service.enqueue_ready_runs(now=now)
    signal = next(wake for wake in agent.conversation_store.wakes.pending() if wake.root_task_id == run["run_id"])
    claim = service.claim_wake(signal, now=now).claim
    assert claim
    repo.mark_run_running(run["run_id"], claim.claim_id, now=now)
    service.park_waiting(claim)
    agent.conversation_store.wakes.mark_handled(signal.wake_signal_id)
    repo.delete_job(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"], now=now + 2)
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"
    assert discovery._has_due_scheduler_fact(agent.home_paths.owner_home_dir)
    fresh, reopened, restarted, _ = _owner(tmp_path, kind)
    for _ in range(4):
        _drain(restarted)
        if reopened.get_active_run(run["run_id"]) is None:
            break
    assert not reopened.get_active_run(run["run_id"])
    assert not reopened.pending_cancellation_runs()
    assert not discovery._has_due_scheduler_fact(fresh.home_paths.owner_home_dir)
    history, errors = reopened.history(job_id=job["job_id"])
    assert not errors and [(row["run_id"], row["status"]) for row in history] == [(run["run_id"], "cancelled")]


@BOTH
def test_archived_review_keeps_last_retry_and_stops_accounting(tmp_path, kind, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.scheduler import repository

    _, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="unconfirmed")
    run, = repo.reserve_due_runs(now=1000)
    key = run["run_id"]
    repo.delete_job(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"], now=1001)
    calls = []
    monkeypatch.setattr(repository, "ARCHIVED_CANCEL_RETRY_LIMIT_COUNT", 1)
    monkeypatch.setattr(service, "cancellation_handler", lambda row: calls.append(row["run_id"]))
    _drain(service)
    progress = service._tick_progress
    retry = progress.cancel_retries[key]
    assert retry.attempts == 1 and retry.delay > 0
    deleted = repo.get_job(job["job_id"], include_deleted=True)
    assert repository.cancel_cleanup_check(deleted, key)["outcome"] == "unknown"
    _drain(service)
    assert progress.cancel_retries[key] is retry and calls == [key]
    assert not repo.pending_cancellation_runs(include_review=False)
    # A complete trusted sweep can excuse only that exact immutable, reviewed retry.
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    progress._attention_scan_after = 0
    _drain(service)
    assert service.tick_slice_idle(now=1011)
    progress.cancel_retries["srun_other"] = retry
    assert not service.tick_slice_idle(now=1011)
    del progress.cancel_retries["srun_other"]
    progress.cancel_retries[key] = replace(retry)
    assert not service.tick_slice_idle(now=1011)
    progress.cancel_retries[key] = retry
    progress._attention_scan_after = 0
    assert not service.tick_slice_idle(now=1011)
    _drain(service)
    assert service.tick_slice_idle(now=1011)
    assert progress.cancel_retries[key] is retry and calls == [key]
    _create(repo, thread_id, name="new-after-review")
    assert not service.tick_slice_idle(now=1011)


@BOTH
def test_manual_review_receipt_is_kept_but_not_a_new_cancel(tmp_path, kind, monkeypatch):
    from agent_py_agent.agent.scheduler.repository import ARCHIVED_CANCEL_RETRY_LIMIT_COUNT

    agent, repo, service, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="review")
    run, = repo.reserve_due_runs(now=1000)
    repo.delete_job(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"], now=1001)
    row, = repo.pending_cancellation_runs()
    for _ in range(ARCHIVED_CANCEL_RETRY_LIMIT_COUNT):
        check = repo.record_cancel_cleanup_check(row, retry=True)
    assert check["outcome"] == "unknown"
    raw = repo.store_path.read_bytes()
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    monkeypatch.setattr(service, "cancellation_handler", lambda row: pytest.fail("duplicate cleanup attempt"))
    _drain(service)
    assert service.tick_slice_idle(now=1011)
    assert not discovery._has_due_scheduler_fact(agent.home_paths.owner_home_dir)
    assert repo.store_path.read_bytes() == raw
    doc = json.loads(raw)
    del doc["jobs"][job["job_id"]]["cancel_cleanup_checks"][run["run_id"]]["outcome_at"]
    assert discovery._scheduler_recovery_pending(doc)


@BOTH
def test_deleted_health_projection_and_legacy_store_can_go_quiet(tmp_path, kind):
    from agent_py_agent.agent.scheduler.monitor_state import (
        persisted_store,
        restore_persisted_store,
    )

    agent, repo, _, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="retirement")
    repo.delete_job(job["job_id"], expected_version=job["version"], now=1001)
    ledger = json.loads(repo.store_path.read_bytes())
    ledger["health_due"] = {job["job_id"]: 599.0}
    assert not persisted_store(ledger)["health_due"]
    assert ledger["health_due"]
    assert not restore_persisted_store(ledger)["health_due"]
    witness = SimpleNamespace(revisions=SimpleNamespace(storage={}))
    key = (repo.owner["provider"], repo.owner["kind"], agent.config.my_agent_owner_id)
    observe = discovery._ActivityDiscovery._observe_future_schedule
    home = agent.home_paths.owner_home_dir
    assert not observe(witness, key, home, ledger, None)
    assert not observe(witness, key, home, ledger, ("epoch", 700.0))
    assert observe(witness, key, home, ledger, ("epoch", None))
    assert key in witness.revisions.storage
    ledger["jobs"][job["job_id"]]["cancel_pending_run_ids"] = ["srun_test"]
    assert not observe(witness, key, home, ledger, ("epoch", None))


@BOTH
@pytest.mark.parametrize("mutation", ("touch", "replace", "recreate", "fresh", "expire", "new_job"))
def test_unwatched_discovery_skips_only_duplicate_decode(tmp_path, kind, mutation, monkeypatch):
    from pathlib import Path

    agent, repo, _, thread_id = _owner(tmp_path, kind)
    job = _create(repo, thread_id, name="former")
    repo.delete_job(job["job_id"], expected_version=job["version"], now=1001)
    path = repo.store_path
    home = agent.home_paths.owner_home_dir
    key = (repo.owner["provider"], repo.owner["kind"], agent.config.my_agent_owner_id)
    target = discovery.OwnerHomeDiscoveryTarget(None, home)
    facts, repairs, reads = [], [], []
    index = SimpleNamespace(note_facts=lambda owner, hard, soft, **kw: facts.append(hard))
    feed = discovery._ActivityDiscovery(tmp_path, index, 120, 20,
                                        lambda *args: repairs.append(True) or ("epoch", None), None)
    try:
        original = Path.read_text

        def count(file, *args, **kwargs):
            if file == path:
                reads.append(1)
            return original(file, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", count)
        monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
        monkeypatch.setattr(discovery, "_owner_fact_kind",
                            lambda root: "hard" if discovery._has_due_scheduler_fact(root) else "none")
        assert feed._probe(key, target) == "none"
        assert len(reads) == 2
        stamp, expiry = feed._retired_ledgers[key]
        for _ in range(10):
            assert feed._probe(key, target) == "none"
        assert len(reads) == 12
        assert feed._retired_ledgers[key] == (stamp, expiry)
        if mutation == "touch":
            path.touch()
        elif mutation == "replace":
            copy = path.with_suffix(".fixture")
            copy.write_bytes(path.read_bytes())
            copy.replace(path)
        elif mutation == "recreate":
            contents = path.read_bytes()
            path.unlink()
            path.write_bytes(contents)
        elif mutation == "fresh":
            monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: False)
        elif mutation == "expire":
            feed._retired_ledgers[key] = stamp, 0
        else:
            _create(repo, thread_id, name="rearmed")
        reads.clear()
        assert feed._probe(key, target) == ("hard" if mutation == "new_job" else "none")
        assert len(reads) == 2
        assert len(repairs) == len(facts) == 12
        assert facts[-1] is (mutation == "new_job")
    finally:
        feed.close()
