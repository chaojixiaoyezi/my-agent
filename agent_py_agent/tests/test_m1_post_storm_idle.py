"""真实合成监控历史：只在同代且完整时省掉后台重复开库；不折叠独立的维护工作。"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace

import pytest

from agent_py_agent.agent.assets import asset_candidates, description_backfill_pass
from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex
from agent_py_agent.agent.user_space import managed_owner_generation, owner_maintenance
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_asset_usage_store import BASE, _job, _owners, _repository, _round


@pytest.fixture
def deleted(tmp_path, monkeypatch):
    # 单测只验证跨拍复用，片内墙钟边界由原大历史测试覆盖。
    monkeypatch.setattr(owner_maintenance, "STORAGE_LANE_SLICE_MS", 5_000)
    owners = _owners(tmp_path)
    for home in owners.values():
        repo = _repository(home)
        job = _job(repo)
        _round(repo, home, job, BASE, [])
        repo.delete_job(job, expected_version=repo.get_job(job)["version"])
        assert not repo.list_jobs()[0] and repo._history_index.checkpoint().complete
    return owners


@pytest.fixture
def history(deleted, monkeypatch):
    owners = deleted
    for home in owners.values():
        assert not _repository(home).maintain_history_index()["stale"]
    checkpoints = []
    original = SchedulerHistoryIndex.checkpoint

    def observe(index, **kwargs):
        checkpoints.append(index.source)
        return original(index, **kwargs)

    monkeypatch.setattr(SchedulerHistoryIndex, "checkpoint", observe)
    return owners, checkpoints


def _advance(home, prior=None, now=100):
    return owner_maintenance.advance_scheduler_history_slice(
        home, previous=prior, log_interval_seconds=60, now=now,
    )


@pytest.mark.parametrize("channel", ["feishu", "local"])
def test_repeated_complete_does_not_reopen_until_expiry_or_rollback(history, channel):
    homes, seen = history
    home = homes[channel]
    first = _advance(home)
    assert first.checkpoint.complete
    latest = replace(first, progressed=True)
    for now in (101, 159, 220, 399):
        latest = _advance(home, latest, now)
        assert latest.checkpoint == first.checkpoint and not latest.progressed
    assert len(seen) == 1
    renewed = _advance(home, latest, 400)
    assert len(seen) == 2
    assert _advance(home, renewed, 399).checkpoint.complete
    assert len(seen) == 3


@pytest.mark.parametrize("component", ["source", "projection", "wal", "journal", "error", "missing"])
def test_any_witness_change_requires_authoritative_checkpoint(history, component, monkeypatch):
    homes, seen = history
    home = homes["local"]
    prior = _advance(home)
    original = SchedulerHistoryIndex.maintenance_stamp

    def changed(index):
        if component == "missing":
            return None
        if component == "error":
            raise OSError("synthetic unavailable")
        fields = list(original(index))
        slot = ("source", "projection", "wal", "journal").index(component)
        fields[slot] = (10, 20, 30, 40, 50)
        return tuple(fields)

    monkeypatch.setattr(SchedulerHistoryIndex, "maintenance_stamp", changed)
    assert _advance(home, prior).checkpoint.complete
    assert len(seen) == 2


def test_proof_cannot_cross_change_during_observation(history, monkeypatch):
    homes, seen = history
    home = homes["feishu"]
    original = SchedulerHistoryIndex.maintenance_stamp
    records = []

    def racing(index):
        records.append(index.source)
        stamp = original(index)
        return stamp if len(records) == 1 else (*stamp[:-1], (10, 20, 30, 40, 50))

    monkeypatch.setattr(SchedulerHistoryIndex, "maintenance_stamp", racing)
    first = _advance(home)
    assert _advance(home, first).checkpoint.complete
    assert len(seen) == 2


def test_incomplete_failed_or_stale_observation_is_not_reused(history):
    homes, seen = history
    home = homes["feishu"]
    prior = _advance(home)
    for changed in (replace(prior, error="busy"), replace(prior, checkpoint=replace(prior.checkpoint, stale=True)),
                    replace(prior, checkpoint=replace(prior.checkpoint, complete=False, cursor=0))):
        assert _advance(home, changed).checkpoint.complete
    assert len(seen) == 4
    assert _advance(homes["local"], prior).checkpoint.complete
    assert seen[-1] == homes["local"].owner_scheduler_history_jsonl and len(seen) == 5


def test_managed_gate_still_runs_and_managed_call_never_carries_a_receipt(history, monkeypatch):
    homes, seen = history
    home = homes["local"]
    prior = _advance(home)
    calls = []

    def admit(phase):
        calls.append(phase)
        return object()

    monkeypatch.setattr(managed_owner_generation, "require_managed_owner_generation", admit)
    second = _advance(home, prior)
    assert _advance(home, second).checkpoint.complete
    assert calls == ["request_admission", "request_admission"] and len(seen) == 3


def test_a_new_append_to_retired_history_is_seen_immediately(history):
    homes, seen = history
    home = homes["feishu"]
    prior = _advance(home)
    repo = _repository(home)
    _round(repo, home, _job(repo, "next"), BASE + 600, [])
    observed = _advance(home, prior)
    assert observed.checkpoint.complete and observed.checkpoint.size > prior.checkpoint.size
    assert observed.progressed and len(seen) == 2
    assert not _advance(home, observed).progressed and len(seen) == 2


def test_gateway_preserves_asset_work_and_covers_more_than_one_priority_queue(history, monkeypatch):
    homes, seen = history
    controller = object.__new__(gateway_loops._GatewayOwnerMaintenanceController)
    controller._scheduler_history_observed = OrderedDict()
    controller.interval = 60
    visits = []
    for module, name in ((owner_maintenance, "refresh_owner_asset_usage"),
                         (asset_candidates, "refresh_owner_asset_candidates"),
                         (description_backfill_pass, "run_owner_description_backfill")):
        monkeypatch.setattr(module, name, lambda agent, home, tag=name: visits.append((tag, home.owner_id)))
    local = homes["local"]
    assert not controller._advance_scheduler_history(local)
    entries = controller._scheduler_history_observed
    for i in range(gateway_loops._OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT):
        entries[local.owner_home_dir.parent / f"fixture_{i}"] = None
    assert not controller._advance_scheduler_history(homes["feishu"])
    assert not controller._advance_scheduler_history(local)
    assert len(visits) == 9 and visits[:3] == visits[-3:]
    assert seen == [local.owner_scheduler_history_jsonl, homes["feishu"].owner_scheduler_history_jsonl]


@pytest.mark.parametrize("channel", ["feishu", "local"])
def test_retired_monitor_clears_old_generation_debt_once_then_reuses(deleted, channel, monkeypatch):
    home = deleted[channel]
    index = _repository(home)._history_index
    baseline = index.checkpoint()
    assert baseline.complete and baseline.stale
    source = index.source.read_bytes()
    calls = []
    real = SchedulerHistoryIndex.maintain

    def observe(self, **kwargs):
        assert kwargs["max_bytes"] == owner_maintenance.STORAGE_LANE_SLICE_BYTES
        assert kwargs["deadline"] == kwargs["io_deadline"] and kwargs["checkpoint"] == baseline
        calls.append(real(self, **kwargs))
        return calls[-1]

    monkeypatch.setattr(SchedulerHistoryIndex, "maintain", observe)
    first = _advance(home)
    assert first.checkpoint == replace(baseline, stale=False) and not first.progressed
    assert first.coverage_key is None and len(calls) == 1
    assert calls[0]["rows"] == calls[0]["bytes"] == calls[0]["purged"] == 0
    second = _advance(home, first, 101)
    assert second.coverage_key is not None and not second.progressed
    assert _advance(home, second, 102) is second and len(calls) == 1
    assert index.source.read_bytes() == source and index.checkpoint() == second.checkpoint


@pytest.mark.parametrize("busy", [True, False])
def test_no_round_or_failed_reclamation_does_not_publish_or_fast_retry(deleted, busy, monkeypatch):
    home = deleted["feishu"]
    calls = []

    def stalled(index, **kwargs):
        calls.append(index.source)
        if busy:
            raise BlockingIOError("synthetic busy")
        return {"rounds": 0, "complete": False}

    monkeypatch.setattr(SchedulerHistoryIndex, "maintain", stalled)
    prior = _advance(home)
    for visit in (1, 2):
        assert len(calls) == visit and not prior.progressed and prior.coverage_key is None
        assert prior.checkpoint.stale and prior.checkpoint.complete is not busy
        if visit == 1:
            prior = _advance(home, prior, 101)


@pytest.mark.parametrize("mutation", ["replace", "truncate"])
def test_rewritten_or_shortened_file_goes_back_through_original_bounded_path(history, mutation):
    homes, seen = history
    home = homes["local"]
    prior = _advance(home)
    path = home.owner_scheduler_history_jsonl
    if mutation == "replace":
        incoming = path.with_suffix(".replacement")
        incoming.write_bytes(path.read_bytes())
        incoming.replace(path)
    else:
        path.write_bytes(b"")
    first = _advance(home, prior, 101)
    assert len(seen) == 2 and first.coverage_key is None
    assert first.checkpoint.generation > prior.checkpoint.generation
    assert first.checkpoint.cursor == first.checkpoint.size == path.stat().st_size
    later = first
    for i in range(5):
        later = _advance(home, later, 102 + i)
        assert later.checkpoint.generation == first.checkpoint.generation
    assert later.coverage_key is not None and len(seen) <= 4


def test_first_signature_is_charged_to_the_original_slice(history, monkeypatch):
    homes, _ = history
    home = homes["feishu"]
    prior = _advance(home)
    elapsed = [0.0]
    original = SchedulerHistoryIndex.maintenance_stamp

    class Clock:
        def monotonic(self):
            return elapsed[0]

    def costly(index):
        elapsed[0] += 6.0
        return original(index)

    monkeypatch.setattr(SchedulerHistoryIndex, "maintenance_stamp", costly)
    monkeypatch.setattr(owner_maintenance, "time", Clock())
    expired = _advance(home, prior, 101)
    assert expired.coverage_key is None and not expired.progressed and expired.history_pending
