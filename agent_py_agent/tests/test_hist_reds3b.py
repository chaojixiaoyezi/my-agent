"""核对候选归档与删除屏障的实际文件访问和跨阶段配额。"""
from datetime import datetime, timedelta, timezone

import pytest

from agent_py_agent.agent.common.json_io import write_private_text_file_atomic_unlocked
from agent_py_agent.agent.memory_store import candidates
from agent_py_agent.agent.memory_store.candidate_ledger import (
    CandidateRows,
    candidate_records_directory,
    read_manifest,
)
from agent_py_agent.agent.memory_store.generation_manifest import StorageTombstones
from agent_py_agent.agent.user_space import owner_quota
from agent_py_agent.tests.test_hist_memory import _file_calls, _finished, _publish_old_plan
from agent_py_agent.tests.test_memory_candidates import candidate


# 函数用途: 旧账只有撤回记录与待审候选时不读正文、不换头，旧写者新添的到期项仍须归档。
@pytest.mark.parametrize("owner", ("owners/local/main", "owners/providers/feishu/users/ou_synthetic"))
def test_no_archivable_status_preserves_head(tmp_path, owner):
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    costs, bodies, unchanged = [], [], []
    for size in (200, 2000):
        path = tmp_path / str(size) / owner / "memory/candidates.jsonl"
        rows = CandidateRows(path, {"root": None, "count": 0})
        pending = candidate(size)
        rows.append(pending)
        for index in range(size):
            rows.append(candidates._transition_candidate(candidate(index), "withdrawn", reviewer="test"))
        _publish_old_plan(rows)
        before = path.read_bytes()
        with _file_calls() as calls:
            assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0
        costs.append(len(calls))
        bodies.append(sum(name.endswith(".row") for _, name in calls))
        unchanged.append(path.read_bytes() == before)

        older = CandidateRows(path, read_manifest(path))
        damaged = older.index.get(older.root, "row/" + older[1].candidate_id)["record"]
        (candidate_records_directory(path) / damaged["ref"]).write_bytes(b"broken")
        older[0] = _finished(pending, now - timedelta(days=45))
        _publish_old_plan(older)
        restarted = candidates.CandidateService(path)
        assert restarted.compact_terminal_candidates(now=now) == 1
        assert restarted.readonly_get(pending.candidate_id).cold_detail_ref
        assert candidates.CandidateService(path).compact_terminal_candidates(now=now) == 0
    print(owner, "归档核验", costs, "正文", bodies, "清单未变", unchanged)
    assert bodies == [0, 0] and all(unchanged)
    assert costs[1] <= costs[0] + 8 and costs[1] < 50


# 函数用途: 让真实目录超过前台快照额度，删除屏障迁移后精确结清库和标记，重启仍能继续准入。
@pytest.mark.parametrize("owner", ("owners/local/main", "owners/providers/feishu/users/ou_synthetic"))
def test_tombstone_migration_preserves_quota_baseline(tmp_path, owner):
    costs, settled = [], []
    for size in (200, 2000):
        home = tmp_path / str(size) / owner
        history = home / "archive/2026-12-20"
        history.mkdir(parents=True)
        for index in range(size):
            (history / f"{index}.json").write_text('{"status":"completed"}')
        path = home / "memory/long_term/memory.jsonl"
        path.parent.mkdir(parents=True)
        baseline = owner_quota.reconcile_owner_quota_slice(home, max_entries=10_000, max_ms=5000)
        assert baseline["complete"] and baseline["usage_authoritative"]
        gate = owner_quota.OwnerQuotaEnforcer(home, max_bytes=100_000_000)
        barrier = StorageTombstones(path)
        with _file_calls() as calls, gate.admission() as admission:
            barrier.ensure_index(write=write_private_text_file_atomic_unlocked, admission=admission)
        costs.append(len(calls))
        ledger = owner_quota._read_quota_ledger(home)
        settled.append(ledger["usage_authoritative"] and ledger["dirty_since"] is None
                       and not ledger["reservations"]
                       and ledger["used_bytes"] == owner_quota.owner_logical_usage_bytes(home, exact=True))
        with StorageTombstones(path).snapshot() as snapshot:
            assert snapshot.blocked([("fresh", "fresh-hash")]) == set()
    print(owner, "迁移", costs, "配额已结清", settled)
    assert all(settled)
    assert costs[1] <= costs[0] + 8
