"""使用账维护：可定位的单轮超时与共享目录发现失败不是同一件事。"""
from __future__ import annotations

import os
import time

import pytest

from agent_py_agent.agent.assets import asset_usage
from agent_py_agent.agent.assets import usage_store as store
from agent_py_agent.agent.common import tool_output_paths as paths
from agent_py_agent.agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade
from agent_py_agent.tests.test_asset_usage_store import (
    BASE,
    EXIT0,
    EXIT10,
    _job,
    _owners,
    _repository,
    _round,
    _rows,
)

NOW = BASE + 7200


@pytest.fixture(params=["local", "feishu"])
def home(tmp_path, request):
    return _owners(tmp_path)[request.param]


def _prepare(home):
    repo = _repository(home)
    job = _job(repo)
    slow = _round(repo, home, job, BASE, EXIT0)
    good = _round(repo, home, job, BASE + 1200, EXIT10)
    with store.usage_connection(home.owner_home_dir) as conn:
        conn.execute("INSERT INTO run_asset_usage VALUES('summary:expired','script','s','runner','','',1,0,'done',?,'')",
                     (NOW - 93 * 86400,))
    return slow, good, job


def _coverage(home):
    return _rows(home, "SELECT run_id,coverage,tool_calls FROM usage_rounds ORDER BY ended_at")


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.name == store.__name__ and r.levelname == "WARNING"]


def _timeout_one(monkeypatch, slow):
    visited = []
    original = store._call_from_index_row

    def lookup(row, wanted):
        if row["task_id"] == slow:
            visited.append(slow)
            raise paths.ToolOutputIndexLookupTimeout("private-lookup-detail")
        return original(row, wanted)

    monkeypatch.setattr(store, "_call_from_index_row", lookup)
    return visited


def test_single_timeout_preserves_other_facts_prunes_and_recovers(home, monkeypatch, caplog):
    slow, good, job = _prepare(home)
    with caplog.at_level("INFO"):
        AutomaticStorageUpgrade._report(home.owner_home_dir, "test", {"status": "complete"})
    owner_ref, = [r.getMessage().split()[1] for r in caplog.records if r.getMessage().startswith("STORAGE_AUTO_UPGRADE ")]
    with monkeypatch.context() as scoped:
        visits = _timeout_one(scoped, slow)
        result = store.run_owner_usage_maintenance_isolated(home, now=NOW)
        assert result["executed"] and result["partial"] and result["pruned"] == 1
        assert (result["rounds"], result["calls"], result["lookup_timeouts"], result["lookup_errors"]) == (1, 5, 1, 0)
        assert _coverage(home) == [(slow, "pending", 0), (good, "complete", 5)]
        assert asset_usage.monitor_usage(home.owner_home_dir, job, now=NOW)["avg_tool_calls"] == 5.0
        assert visits == [slow]
        message, = _warnings(caplog)
        for field in (owner_ref, "phase=pending_extraction", "batch_size=2", "consecutive_failures=1",
                      "error_type=ToolOutputIndexLookupTimeout"):
            assert field in message.split()
        owner_id = home.owner_home_dir.relative_to(home.owners_dir).as_posix()
        assert owner_id == (home.owner_id or "local/main")
        assert all(value not in message for value in (str(home.owner_home_dir), owner_id, slow,
                                                       "private-lookup-detail"))
    details = asset_usage.round_invocations(home.owner_home_dir, good)
    recovered = store.run_owner_usage_maintenance_isolated(home, now=NOW + 901)
    assert (recovered["rounds"], recovered["calls"], recovered["partial"]) == (1, 2, False)
    assert _coverage(home) == [(slow, "complete", 2), (good, "complete", 5)]
    assert asset_usage.round_invocations(home.owner_home_dir, good) == details
    assert not _rows(home, "SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'")


def test_due_attempts_only_terminal_error_after_three_and_later_batches_drain(home, monkeypatch, caplog):
    slow, good, job = _prepare(home)
    visits = _timeout_one(monkeypatch, slow)
    first = store.run_owner_usage_maintenance(home, now=NOW, max_rounds=1)
    assert _coverage(home) == [(slow, "pending", 0), (good, "complete", 5)]
    assert first["partial"] and first["pruned"] == 1
    skipped = store.run_owner_usage_maintenance(home, now=NOW + 1, max_rounds=1)
    assert visits == [slow] and skipped["partial"] and skipped["rounds"] == 0
    second = store.run_owner_usage_maintenance(home, now=NOW + 900)
    assert second["partial"] and _coverage(home)[0] == (slow, "pending", 0)
    third = store.run_owner_usage_maintenance(home, now=NOW + 1800)
    assert (third["partial"], third["lookup_errors"]) == (False, 1)
    assert _coverage(home) == [(slow, "error", 0), (good, "complete", 5)]
    assert asset_usage.monitor_usage(home.owner_home_dir, job, now=NOW)["coverage"] == {
        "rounds_extracted": 1, "rounds_pending": 0, "rounds_without_calls": 1}
    store.run_owner_usage_maintenance(home, now=NOW + 2700)
    assert visits == [slow] * 3
    assert [f"consecutive_failures={n}" in line.split() for n, line in enumerate(_warnings(caplog), 1)] == [True] * 3
    assert not _rows(home, "SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'")


def test_shared_group_generation_change_is_not_a_bad_round(home, monkeypatch, caplog):
    slow, good, _job_id = _prepare(home)
    group = home.owner_home_dir / "runs" / "fixture"
    group.mkdir(parents=True)
    original = paths._historical_group_roots
    lookup = paths.tool_output_index_paths_for_lookup
    reads = []

    # 函数用途: 维护已按轮次定位。只在本例的共享查找入口交错一次真实的目录换代。
    def discover(root, *, include_history):
        assert include_history is False
        paths.historical_tool_output_index_paths(root)
        return lookup(root, include_history=include_history)

    def changing(directory):
        yield from original(directory)
        if directory == group:
            reads.append(1)
            (directory / f"attempt-{len(reads)}").mkdir()
            stamp = directory.stat().st_mtime + 1
            os.utime(directory, (stamp, stamp))

    assert paths.TOOL_OUTPUT_INDEX_DEADLINE.get() is None
    with monkeypatch.context() as scoped:
        scoped.setattr(paths, "_historical_group_roots", changing)
        scoped.setattr(paths, "tool_output_index_paths_for_lookup", discover)
        for turn in range(4):
            result = store.run_owner_usage_maintenance_isolated(home, now=NOW + 900 * turn)
            assert result["executed"] and result["partial"] and result["lookup_errors"] == 0
            assert result["pruned"] == int(turn == 0)
            store.run_owner_usage_maintenance_isolated(home, now=NOW + 900 * turn + 1)
            assert len(reads) == turn + 1
            assert _coverage(home) == [(slow, "pending", 0), (good, "pending", 0)]
    assert len(_warnings(caplog)) == 4
    assert all("cause=shared_discovery" in line for line in _warnings(caplog))
    clean = store.run_owner_usage_maintenance_isolated(home, now=NOW + 3600)
    assert (clean["rounds"], clean["calls"], clean["partial"]) == (2, 7, False)


def test_outer_deadline_is_not_extended_or_used_as_a_round_strike(home, caplog):
    slow, good, _job_id = _prepare(home)
    token = paths.TOOL_OUTPUT_INDEX_DEADLINE.set(0.0)
    try:
        result = store.run_owner_usage_maintenance_isolated(home, now=NOW)
        assert result["executed"] and result["partial"] and result["pruned"] == 1
        assert paths.TOOL_OUTPUT_INDEX_DEADLINE.get() == 0.0
        assert "cause=outer_deadline" in _warnings(caplog)[0]
        assert _coverage(home) == [(slow, "pending", 0), (good, "pending", 0)]
    finally:
        paths.TOOL_OUTPUT_INDEX_DEADLINE.reset(token)
    assert store.run_owner_usage_maintenance(home, now=NOW + 900)["rounds"] == 2


def test_busy_shared_discovery_is_not_deadline_expiry(home, caplog, monkeypatch):
    _prepare(home)
    directory = paths.tool_output_root(home.owner_home_dir)
    (directory / paths.TOOL_OUTPUT_SEALED_MANIFEST_NAME).write_text('{"version":1,"segments":[]}', encoding="utf-8")
    original = paths._ManifestRead.read
    nested = []

    # 函数用途: 共享封存清单读取器持锁时进入同一用户的维护，复现非阻塞争用。
    def overlap(state, handle):
        nested.append(store.run_owner_usage_maintenance_isolated(home, now=NOW))
        return original(state, handle)

    token = paths.TOOL_OUTPUT_INDEX_DEADLINE.set(time.monotonic() + 300)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(paths._ManifestRead, "read", overlap)
            paths.sealed_tool_output_index_paths_in(directory)
        result, = nested
        assert result["executed"] and result["partial"] and result["pruned"] == 1
        assert "cause=context_discovery" in _warnings(caplog)[0]
    finally:
        paths.TOOL_OUTPUT_INDEX_DEADLINE.reset(token)
    assert store.run_owner_usage_maintenance(home, now=NOW + 900)["rounds"] == 2


def test_full_scan_is_not_the_lookup_deadline_and_quiet_refresh_is_unchanged(home, caplog):
    slow, good, _job_id = _prepare(home)
    path = home.owner_home_dir / "blobs" / "tool_outputs" / "index.jsonl"
    with path.open("ab") as stream:
        stream.write(b"{}\n" * 400_000)
    assert path.stat().st_size > 1024 * 1024
    facts = [{"run_id": slow, "started_at": BASE}, {"run_id": good, "started_at": BASE + 1200}]
    assert store.collect_round_calls(home.owner_home_dir, facts, allow_full_scan=True, deadline=0.0)[3] == {slow, good}
    marker = home.owner_data_dir / "maintenance.json"
    before = marker.stat().st_mtime_ns if marker.exists() else None
    result = store.refresh_owner_usage_if_due(home, interval_seconds=900, now=NOW)
    assert (result["rounds"], result["calls"], result["partial"]) == (2, 7, False)
    assert _coverage(home) == [(slow, "complete", 2), (good, "complete", 5)]
    assert store.refresh_owner_usage_if_due(home, interval_seconds=900, now=NOW + 901)["reason"] == "unchanged"
    assert not _warnings(caplog)
    assert (marker.stat().st_mtime_ns if marker.exists() else None) == before


@pytest.mark.parametrize(("method", "phase"), [("history_window", "history_page"), ("prune_usage", "prune")])
def test_pass_failure_names_phase_counts_once_and_resets_on_success(home, caplog, monkeypatch, method, phase):
    _prepare(home)

    def fail(*args, **kwargs):
        raise RuntimeError("private-failure-detail")

    for _ in range(2):
        with monkeypatch.context() as scoped:
            scoped.setattr(store, method, fail)
            result = store.run_owner_usage_maintenance_isolated(home, now=NOW)
            assert result["reason"] == "asset_usage_unavailable"
        assert store.run_owner_usage_maintenance_isolated(home, now=NOW + 100)["executed"]
    messages = _warnings(caplog)
    assert len(messages) == 2
    for line in messages:
        assert f"phase={phase}" in line and "consecutive_failures=1" in line.split()
        assert "private-failure-detail" not in line


def test_timeout_during_single_round_build_respects_backoff_and_owner_state(tmp_path, monkeypatch):
    homes = _owners(tmp_path)
    local, other = homes["local"], homes["feishu"]
    slow, good, _job_id = _prepare(local)
    _prepare(other)
    original = store.build_round_rows

    def build(facts, *args, **kwargs):
        if facts["run_id"] == slow:
            raise paths.ToolOutputIndexLookupTimeout
        return original(facts, *args, **kwargs)

    monkeypatch.setattr(store, "build_round_rows", build)
    assert store.refresh_owner_usage_if_due(local, interval_seconds=1, now=NOW)["partial"]
    assert _coverage(local) == [(slow, "pending", 0), (good, "complete", 5)]
    assert store.refresh_owner_usage_if_due(other, interval_seconds=1, now=NOW)["calls"] == 7
    assert not _rows(other, "SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'")
    assert store.refresh_owner_usage_if_due(local, interval_seconds=1, now=NOW + 1)["partial"]
    assert _coverage(local) == [(slow, "pending", 0), (good, "complete", 5)]
    with store.usage_connection(local.owner_home_dir) as conn:
        store.prune_usage(conn, now=NOW + 100 * 86400)
    assert not _rows(local, "SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'")


def test_late_timeout_cannot_downgrade_a_concurrent_success(home, monkeypatch):
    slow, good, _job_id = _prepare(home)
    original = store._call_from_index_row
    won = []

    def overlap(row, wanted):
        if row["task_id"] == slow and not won:
            won.append(True)
            assert store.run_owner_usage_maintenance(home, now=NOW)["calls"] == 7
            raise paths.ToolOutputIndexLookupTimeout
        return original(row, wanted)

    monkeypatch.setattr(store, "_call_from_index_row", overlap)
    result = store.run_owner_usage_maintenance_isolated(home, now=NOW)
    assert result["executed"] and not result["partial"]
    assert _coverage(home) == [(slow, "complete", 2), (good, "complete", 5)]
    assert not _rows(home, "SELECT 1 FROM usage_state WHERE key LIKE 'lookup_retry:%'")
