"""Wake 通知分页和 Curator 降版游标接管的双 owner 回归。"""

import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from agent_py_agent.agent.memory_store import project_bindings
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.curator_due import localized_now
from agent_py_agent.agent.memory_store.curator_lease import release_curator_lease
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli.gateway_loops import _OwnerWakeHints
from agent_py_agent.tests.test_wave_j_curator_resume import (
    _curator,
    _now,
    _project_candidate,
    _receipts,
)
from agent_py_agent.tests.test_wave_j_curator_resume import owner as owner
from agent_py_agent.tests.test_wave_k_wake_notifications import _OWNERS, _sources


@pytest.mark.parametrize("scope", _OWNERS, ids=["tui-local-main", "feishu-scoped"])
def test_runtime_notice_finishes_with_continuous_real_wal_writes(tmp_path, monkeypatch, scope):
    context, repos = _sources(tmp_path)
    writer = repos[scope]
    due = time.time() + 600
    with writer.transaction() as conn:
        conn.execute(
            "INSERT INTO wake_queue(wake_id, root_task_id, next_due_at, retry_after, created_at, updated_at) "
            "WITH RECURSIVE items(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM items WHERE n<768) "
            "SELECT printf('backoff-%04d',n), printf('task-%04d',n), ?, ?, ?, ? FROM items",
            (due - 60, due + 600, due - 120, due - 120),
        )

    hints = _OwnerWakeHints(context)
    scheduled = threading.Event()
    pages = []
    read_page = RuntimeRepository.runtime_wake_page
    schedule = hints.timer.schedule

    def read_and_churn(repo, *, cursor=None, deadline):
        assert repo.db_path == writer.db_path and repo.read_only and repo.existing_only
        result = read_page(repo, cursor=cursor, deadline=deadline)
        if result[1] is not None:
            before = hints._runtime_source_version(writer.db_path)
            writer.create_task(owner_id="/".join(scope), title="并行业务写入")
            after = hints._runtime_source_version(writer.db_path)
            assert before[0][:2] == after[0][:2] and before[1] != after[1]
        pages.append(cursor)
        return result

    def schedule_and_signal(key, when):
        schedule(key, when)
        if key == (scope, "runtime_wake") and when == due:
            scheduled.set()

    monkeypatch.setattr(RuntimeRepository, "runtime_wake_page", read_and_churn)
    monkeypatch.setattr(hints.timer, "schedule", schedule_and_signal)
    # 冷库的有界只读查询不会创建 WAL。保留真实读快照，确保跨页期间 WAL 一直存在，写者仍可追加。
    with closing(sqlite3.connect(writer.db_path, timeout=0)) as observer:
        assert observer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        observer.execute("BEGIN")
        assert observer.execute("SELECT count(*) FROM wake_queue").fetchone()[0] == 768
        hints.start()
        try:
            candidate = writer.upsert_wake(root_task_id="ready", next_due_at=due)
            assert scheduled.wait(5)
            with hints._due_work_lock:
                assert hints._runtime_armed[scope] == due
            assert hints.index.row(scope)["next_wake_at"] == due
            assert 4 <= len(pages) <= 8 and pages.count(None) == 2
            assert hints.events["runtime_wake"].is_set()
            assert writer.next_runtime_wake()["wake_id"] == candidate["wake_id"]
            assert hints._hint_failures == 0
        finally:
            hints.close()


def _overwrite_legacy_cursor(curator, when):
    store = curator.state_store
    _, lease = store.acquire(reason="interval", config_revision=curator.config.revision(), lease_seconds=60, now=when)
    try:
        legacy = {}
        curator._pending_promotable_candidate_ids(
            limit=32, lease_id=lease["lease_id"], scanned_at=when.isoformat(),
            cursor_out=legacy, effective_config=curator.config,
        )
        assert "retry" not in legacy and "scan_active" not in legacy
        store.advance_candidate_scan(lease["lease_id"], legacy)
    finally:
        release_curator_lease(store, lease["lease_id"])
    return legacy


def _drain_until_receipt(curator, when, candidate_id):
    for index in range(6):
        result = curator.run_if_due(now=when + timedelta(seconds=61 * index))
        cursor = curator.state_store.load().candidate_scan_cursor
        assert len(cursor.get("retry", {})) <= 128 and len(json.dumps(cursor)) <= 32768
        if candidate_id in (item["candidate_id"] for item in result.promotion_results):
            return result, index + 1
    pytest.fail("有界续页未执行原候选的绑定义务")


@pytest.mark.parametrize("archived", [False, True], ids=["hot", "cold"])
def test_curator_reseeds_legacy_cursor_on_next_daily_pass(owner, tmp_path, monkeypatch, archived):
    agent, _, _ = owner
    home = agent.home_paths.owner_home_dir
    workspace = tmp_path / "project"
    workspace.mkdir()
    fillers = agent.memory_candidates.observe_many([
        CandidateObservation(
            candidate_type="lesson", content=f"保留人工审核的历史条目 {index}",
            origin="model_inferred", subject_key=f"review.{index}", scope=MemoryScope("personal", "personal"),
        )
        for index in range(65)
    ])
    assert len({candidate.candidate_id for candidate in fillers}) == 65
    candidate = _project_candidate(owner, "project:reseed", workspace)
    curator = _curator(agent, monkeypatch)
    start = _now(curator)

    def interrupted(owner_home, project, target, *, expected_identity, publication):
        assert (owner_home, project, target, publication[1]) == (
            home, "project:reseed", workspace.resolve(), candidate.candidate_id,
        )
        raise OSError("暂时无法发布项目绑定")

    with monkeypatch.context() as fault:
        fault.setattr(project_bindings, "record", interrupted)
        first, _ = _drain_until_receipt(curator, start, candidate.candidate_id)
    assert _receipts(first)[candidate.candidate_id]["project_binding_status"] == "pending"
    assert first.formal_commits == 1 and agent.memory_candidates.get(candidate.candidate_id).status == "promoted"
    stored = curator.state_store.load().candidate_scan_cursor
    assert stored["retry"][candidate.candidate_id]["binding_only"]
    assert datetime.fromisoformat(stored["retry"][candidate.candidate_id]["retry_at"]) > start

    if archived:
        assert agent.memory_candidates.compact_terminal_candidates(now=start + timedelta(days=35)) == 1
        window, _, _, _ = agent.memory_candidates.readonly_window()
        stored_row = next(row for row in window if row.candidate_id == candidate.candidate_id)
        assert stored_row.cold_detail_ref and not stored_row.evidence_refs
        assert agent.memory_candidates.get(candidate.candidate_id).evidence_refs
    legacy = _overwrite_legacy_cursor(curator, start + timedelta(minutes=8))
    assert legacy["scan"]["wrapped"] and not legacy["active"]
    assert curator.state_store.load().candidate_scan_cursor == legacy
    assert project_bindings.lookup(home, workspace) == ()
    formal = agent.memory.path
    before = formal.read_bytes(), formal.stat().st_mtime_ns

    restarted = _curator(agent, monkeypatch)
    daily = localized_now(start, restarted.timezone_name).replace(hour=23, minute=1)
    result, pages = _drain_until_receipt(restarted, daily, candidate.candidate_id)

    assert pages > 1
    assert _receipts(result)[candidate.candidate_id]["project_binding_status"] == "settled"
    assert result.formal_commits == 0
    assert project_bindings.lookup(home, workspace) == ("project:reseed",)
    assert (formal.read_bytes(), formal.stat().st_mtime_ns) == before
    finished = restarted.state_store.load().candidate_scan_cursor
    assert finished["retry"] == {} and not finished["active"]
    before_generation = project_bindings.generation(home, workspace)
    assert not restarted.run_if_due(now=daily + timedelta(minutes=10)).promotion_results
    assert project_bindings.generation(home, workspace) == before_generation
