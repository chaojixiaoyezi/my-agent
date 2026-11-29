from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent import local_storage
from agent_py_agent.agent.local_storage import maintenance as local_maintenance
from agent_py_agent.agent.local_storage.event_segment_proofs import (
    events_daily_has_segments,
    expire_legacy_event_segments_without_db,
)
from agent_py_agent.agent.local_storage.events import event_segment_manifest_path
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_maintenance, storage_lanes
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_s2_1_event_segment_proofs import _insert, _line
from agent_py_agent.tests.test_scale_s4_runtime_history_catchup_vacuum import _fill, _vacuum_backlog


@dataclass(frozen=True, kw_only=True)
class _HeadroomRequest(StorageLaneRequest):
    foreground_headroom_low: Callable[[], bool]


# 函数用途: 用隔离目录的真实运行库及独立观察连接验证持久游标和页数。
@pytest.fixture
def database(tmp_path):
    home = home_paths(tmp_path / "runtime-owner")
    _policy(home)
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    with closing(sqlite3.connect(repo.db_path)) as conn:
        yield home, repo, conn


# 函数用途: 给真实存储通道装配隔离预算和当前测试的内存探针。
def _request(home, probe, *, commit=None):
    return _HeadroomRequest(
        "runtime_history", home, 200 * 86400, {}, StorageLaneBudget(2000, None, None),
        False, commit is not None, None, commit, foreground_headroom_low=probe,
    )


# LLM: 两种交错都使用真实 SQLite 提交，探针只控制追赶轮的启动。
# 函数用途: 核对前台压力出现前的实际轮数、持久续点及恢复后的完整计数。
@pytest.mark.parametrize("quiet_rounds", [0, 1])
def test_runtime_history_pauses_between_catchup_rounds_and_resumes(database, monkeypatch, quiet_rounds):
    home, _, conn = database
    _fill(home, conn, 600)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)
    signals = iter([False] * quiet_rounds + [True])
    request = _request(home, lambda: next(signals))

    paused = retention.maintain_runtime_history_lane(request, report_pacing=True)
    assert paused["catchup_rounds"] == quiet_rounds
    assert paused["paused_for_headroom"] and not paused["complete"]
    assert paused["deferred_reason"] == "foreground_headroom_low"
    if quiet_rounds == 0:
        assert 0 < paused["items"] <= RETENTION_SCAN_SLICE_ENTRIES
    else:
        assert paused["items"] > RETENTION_SCAN_SLICE_ENTRIES
    cursor = paused["cursor"]["runtime_events"]
    assert cursor == retention._history_cursor(conn, "runtime_events") > 0
    assert 0 < paused["deleted_events"] < 600
    remaining = conn.execute("SELECT count(*) FROM runtime_events").fetchone()[0]
    assert remaining == 600 - paused["deleted_events"]

    resumed = replace(request, cursor=paused["cursor"], foreground_headroom_low=lambda: False)
    receipts = [paused]
    for _ in range(8):
        current = retention.maintain_runtime_history_lane(resumed, report_pacing=True)
        assert not current["paused_for_headroom"]
        receipts.append(current)
        if current["complete"]:
            break
        resumed = replace(resumed, cursor=current["cursor"])
    assert receipts[-1]["complete"]
    assert sum(receipt["deleted_events"] for receipt in receipts) == 600
    assert sum(receipt["deleted_llm_records"] for receipt in receipts) == 600


# 函数用途: 核对原通道回执校验仍接收已暂停但可续作的结果。
def test_runtime_headroom_deferral_fits_the_shared_lane_receipt(database):
    home, _, conn = database
    _fill(home, conn, 600)
    paused = validate_lane_receipt(retention.maintain_runtime_history_lane(_request(home, lambda: True)))
    assert not paused["complete"]
    assert paused["deferred_reason"] == "foreground_headroom_low"


# 函数用途: 验证前台压力暂停实际页回收、解除后恢复，且不跨越原写门。
def test_runtime_vacuum_waits_for_foreground_headroom(database):
    home, repo, conn = database
    _vacuum_backlog(conn)
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    commits = []

    # 函数用途: 记录真实页回收是否进入本次提交窗口。
    def commit(operation):
        commits.append(operation)
        return operation()

    request = _request(home, lambda: True, commit=commit)
    receipt = {"complete": True}
    assert retention._runtime_history_vacuum(repo, repo.db_path, request, request.budget, receipt=receipt) == 0
    assert receipt == {"complete": False, "deferred_reason": "foreground_headroom_low"}
    assert commits == []
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] == free

    quiet = replace(request, foreground_headroom_low=lambda: False)
    assert retention._runtime_history_vacuum(repo, repo.db_path, quiet, quiet.budget) > 0
    assert len(commits) == 1
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] < free


# 函数用途: 准备真实旧工作区别名、固定策略截止和五个月前的事件。
@pytest.fixture
def old_workspace(tmp_path):
    home = home_paths(tmp_path / "owner")
    directory = home.owner_home_dir / "workspace/runtime/workspaces/old-scope/local_store"
    segments = directory / "events-daily"
    segments.mkdir(parents=True)
    now = datetime(2026, 11, 25, 12, tzinfo=timezone.utc).timestamp()
    old = datetime(2026, 6, 25, tzinfo=timezone.utc).timestamp()
    _policy(home)
    return home, directory, segments, now, old


# 函数用途: 将现有 V2 策略原样写入隔离 owner，允许覆盖保全及按龄选项。
def _policy(home, **overrides):
    policy = replace(MemoryRetentionPolicy(audit_days=90), **overrides)
    home.owner_retention_json.parent.mkdir(parents=True, exist_ok=True)
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding="utf-8")


# 函数用途: 写入独立的历史封存段，不伪造数据库投影或 manifest。
def _seal(segments, name, event_id, created_at):
    path = segments / name
    path.write_bytes(_line(event_id, created_at))
    return path


# LLM: 有库分支核对真实 SQL，小库和无活动 JSONL 都不会挡住按龄步骤；无库分支禁用 Store 构造。
# 函数用途: 测试实际旧工作区发现及按策略删除，不误建 local.db。
@pytest.mark.parametrize("with_database", [False, True])
def test_old_workspace_discovers_and_expires_legacy_segments(old_workspace, monkeypatch, with_database):
    home, directory, segments, now, old = old_workspace
    expired = _seal(segments, "2026-06-25.jsonl", "old-event", old)
    retained = _seal(segments, "2026-06-26.jsonl", "old-name-recent-tail", now)
    retained_boundary = _seal(segments, "2026-08-26.jsonl", "one-day-margin", old)
    db_path = directory / "local.db"
    if with_database:
        store = local_storage.LocalStore(db_path, enable_fts=False)
        _insert(store, [("old-event", old), ("recent-event", now)])
    else:
        assert owner_maintenance._local_store_database_paths(home.owner_home_dir, include_event_files=True) == ([], [])

        # 函数用途: 无库维护若误走 Store 构造则立即使测试失败。
        def refuse_store(*args, **kwargs):
            pytest.fail("segment-only maintenance constructed a LocalStore")

        monkeypatch.setattr(local_storage, "LocalStore", refuse_store)
    assert not (directory / "events.jsonl").exists()
    summary = owner_maintenance._maintain_local_store_events(home, now=now)
    assert summary["executed"] and summary["ok"]
    assert summary["expired_by_age"] == summary["removed_segments"] == summary["deleted_jsonl"] == 1
    assert summary["deleted_db"] == int(with_database)
    assert not expired.exists() and retained.is_file() and retained_boundary.is_file()
    assert db_path.exists() is with_database
    if with_database:
        with store._connection() as conn:
            assert [row[0] for row in conn.execute("SELECT event_id FROM events")] == ["recent-event"]


# 函数用途: 验证禁用按龄及缺失策略时不删无库封存段，也不创建数据库。
@pytest.mark.parametrize("policy_change", ["disabled", "zero_days", "missing"])
def test_segment_only_workspaces_do_not_expire_without_an_age_policy(old_workspace, policy_change):
    home, directory, segments, now, old = old_workspace
    expired = _seal(segments, "2026-06-25.jsonl", "old-event", old)
    if policy_change == "disabled":
        _policy(home, maintenance_enabled=False)
    elif policy_change == "zero_days":
        _policy(home, audit_days=0)
    else:
        home.owner_retention_json.unlink()
    summary = owner_maintenance._maintain_local_store_events(home, now=now)
    assert summary["removed_segments"] == summary["deleted_db"] == 0
    assert expired.is_file() and not (directory / "local.db").exists()


# 函数用途: 验证 hold 与坏策略在任何库或封存目录发现前否决，原数据逐项保留。
@pytest.mark.parametrize("reason", ["legal_hold", "legal_hold_task", "retention_not_safe"])
def test_policy_vetoes_row_and_segment_deletion_before_discovery(old_workspace, monkeypatch, reason):
    home, directory, segments, now, old = old_workspace
    expired = _seal(segments, "2026-06-25.jsonl", "row-held", old)
    store = local_storage.LocalStore(directory / "local.db", enable_fts=False)
    _insert(store, [("row-held", old)])
    if reason == "retention_not_safe":
        home.owner_retention_json.write_text("{broken", encoding="utf-8")
    else:
        _policy(home, **({"legal_hold": True} if reason == "legal_hold" else {"legal_hold_task_ids": ("task",)}))

    # 函数用途: 拒绝在否决之后进行任何存储发现。
    def unexpected_discovery(*args, **kwargs):
        pytest.fail("discovery took place despite the policy veto")

    monkeypatch.setattr(owner_maintenance, "_local_store_database_paths", unexpected_discovery)
    assert owner_maintenance._maintain_local_store_events(home, now=now) == {"executed": False, "reason": reason}
    assert expired.is_file()
    with store._connection() as conn:
        assert [row[0] for row in conn.execute("SELECT event_id FROM events")] == ["row-held"]


# 函数用途: 验证损坏段隔离与按龄删除沿现行策略写门执行，两拍分别保留和清理隔离证据。
def test_db_less_cleanup_gates_every_mutation_and_isolates_corruption(old_workspace, monkeypatch):
    home, directory, segments, now, old = old_workspace
    bad = segments / "2026-06-23.jsonl"
    bad.write_bytes(b"{broken\n")
    good = _seal(segments, "2026-06-25.jsonl", "old-event", old)
    event_segment_manifest_path(good).write_text("legacy companion", encoding="utf-8")
    quarantine = segments / "quarantine"
    quarantine.mkdir()
    already_quarantined = _seal(quarantine, "2026-06-22.q1.jsonl", "prior", old)
    inside = False
    real_unlink = Path.unlink
    real_unlink_leaf = os.unlink
    real_rename = os.rename
    build_policy_gate = local_maintenance.build_local_events_policy_gate

    def observe_policy_gate(*args, **kwargs):
        policy_gate = build_policy_gate(*args, **kwargs)

        def gate(operation):
            def checked_operation():
                nonlocal inside
                assert not inside
                inside = True
                try:
                    return operation()
                finally:
                    inside = False

            return policy_gate(checked_operation)

        return gate

    # 函数用途: 核对同一隔离目录文件的路径式删除发生在门内。
    def unlink(path, *args, **kwargs):
        if path.is_relative_to(segments):
            assert inside
        return real_unlink(path, *args, **kwargs)

    # 函数用途: 核对坏段的重命名发生在门内。
    def rename(source, target, *args, **kwargs):
        if Path(source).is_relative_to(segments):
            assert inside
        return real_rename(source, target, *args, **kwargs)

    # 目录描述符方式删普通段、manifest 和隔离段时也必须经过同一策略写门。
    def unlink_leaf(path, *args, **kwargs):
        if Path(path).name in {good.name, event_segment_manifest_path(good).name, already_quarantined.name, bad.name}:
            assert inside
        return real_unlink_leaf(path, *args, **kwargs)

    monkeypatch.setattr(local_maintenance, "build_local_events_policy_gate", observe_policy_gate)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(os, "unlink", unlink_leaf)
    monkeypatch.setattr(os, "rename", rename)
    summary = owner_maintenance._maintain_local_store_events(home, now=now)
    assert summary["quarantined_segments"] == 1
    assert summary["removed_segments"] == summary["expired_by_age"] == 2
    assert summary["errors"][0]["code"] == "event_segment_quarantined"
    assert (quarantine / bad.name).exists() and (quarantine / "2026-06-23.quarantine.json").exists()
    assert not good.exists() and not event_segment_manifest_path(good).exists()
    assert not already_quarantined.exists() and not (directory / "local.db").exists()

    # 只有隔离段时仍能发现工作区，后续独立一片才清理本次隔离的证据。
    assert events_daily_has_segments(segments)
    resumed = owner_maintenance._maintain_local_store_events(home, now=now)
    assert resumed["removed_segments"] == 1
    assert not events_daily_has_segments(segments)


# 函数用途: 核对尾窗预算不越界，未消费的段由下一片重试。
def test_db_less_cleanup_reports_partial_byte_budget(old_workspace):
    _, _, segments, now, old = old_workspace
    first = _seal(segments, "2026-06-24.jsonl", "first", old)
    second = _seal(segments, "2026-06-25.jsonl", "second", old)
    budget = first.stat().st_size
    result = expire_legacy_event_segments_without_db(segments, age_before=now, max_bytes=budget)
    assert not result["complete"]
    assert result["scanned_bytes"] == budget and result["removed_segments"] == 1
    assert not first.exists() and second.is_file()
    resumed = expire_legacy_event_segments_without_db(segments, age_before=now, max_bytes=second.stat().st_size)
    assert resumed["complete"] and resumed["removed_segments"] == 1
    assert not second.exists()


# 函数用途: 验证目录和叶子链接既不能发现为工作区，也不能触发外部删除。
@pytest.mark.parametrize("link_kind", ["root", "quarantine", "segment"])
def test_segment_discovery_does_not_follow_links(old_workspace, tmp_path, link_kind):
    home, _, segments, now, old = old_workspace
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = _seal(outside, "2026-06-25.jsonl", "outside", old)
    if link_kind == "root":
        segments.rmdir()
        segments.symlink_to(outside, target_is_directory=True)
    elif link_kind == "quarantine":
        (segments / "quarantine").symlink_to(outside, target_is_directory=True)
    else:
        (segments / protected.name).symlink_to(protected)
    assert not events_daily_has_segments(segments)
    assert owner_maintenance._maintain_local_store_events(home, now=now)["reason"] == "no_local_store"
    assert protected.is_file()


# LLM: 集成补测（变异 W5M6 存活）：发现层已拒绝链接，这里直接走单库维护入口（兼容旧目录调用）。
#   封存目录是链接时必须整体拒绝，不能落到无库清理或 LocalStore 维护。
# 函数用途: 验证直接维护封存目录为链接的工作区时报告不安全路径，外部段保持原样。
def test_direct_event_store_maintenance_refuses_linked_segment_dir(old_workspace, tmp_path):
    _, directory, segments, now, old = old_workspace
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = _seal(outside, "2026-06-25.jsonl", "outside", old)
    segments.rmdir()
    segments.symlink_to(outside, target_is_directory=True)
    result = owner_maintenance._maintain_event_store(directory, now=now, age_before=now)
    assert result == {"executed": False, "reason": "unsafe_event_store_path", "counts_complete": False}
    assert protected.is_file()



# 函数用途: 验证写门里发现过期段已被同名替换时不会复用旧尾窗证明。
def test_db_less_cleanup_retains_replaced_segment(old_workspace):
    _, _, segments, now, old = old_workspace
    segment = _seal(segments, "2026-06-25.jsonl", "old-event", old)
    replacement = _seal(segments, "replacement.tmp", "recent", now)
    contents = replacement.read_bytes()

    # 函数用途: 在进入末门时模拟并发写者发表另一份同名封存段。
    def replace_before_commit(operation):
        replacement.replace(segment)
        return operation()

    result = expire_legacy_event_segments_without_db(
        segments, age_before=now, max_bytes=segment.stat().st_size, write=replace_before_commit,
    )
    assert result["removed_segments"] == 0
    assert result["errors"] == [{
        "code": "event_segment_expiration_failed", "path": segment.name, "error_type": "OSError",
    }]
    assert segment.read_bytes() == contents
