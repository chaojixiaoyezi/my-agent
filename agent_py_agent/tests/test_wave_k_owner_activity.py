"""Wave K H4 #7 的双 owner 分页、退避与旧投影兼容回归。"""

import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex, next_hint_revision


@pytest.mark.parametrize("due_owner", [("local", "main", "main"), ("feishu", "user", "healthy")])
@pytest.mark.parametrize("kind", ["runtime_wake", "scheduler_due", "maintenance"])
def test_due_owner_keeps_a_slot_when_other_owners_fail(tmp_path, monkeypatch, due_owner, kind):
    now = 1000
    freshness = 60
    monkeypatch.setattr("agent_py_agent.agent.owner_activity_index.time.time", lambda: now)

    def priority(limit):
        return index.priority_owners(now=now, facts_before=now - freshness, limit=limit)

    path = tmp_path / "activity.sqlite3"
    index = OwnerActivityIndex(path)
    broken = [("feishu", "user", f"broken-{number:02}") for number in range(12)]
    index.rebuild(broken)
    for owner in broken:
        index.note_deadline(owner, kind, now - 1, revision=next_hint_revision())
        index.note_facts(owner, None, None, revision=next_hint_revision())
    index.note_facts(due_owner, False, False, revision=next_hint_revision())
    index.note_deadline(due_owner, kind, now, revision=next_hint_revision())

    assert priority(1) == [due_owner]
    assert priority(4) == [due_owner]

    # 复开索引仍保留重试时刻。失败的前页移到队尾，其余 owner 有机会前进。
    index = OwnerActivityIndex(path)
    now += freshness
    seen = set()
    for _ in range(4):
        due, *page = priority(4)
        assert due == due_owner
        assert len(page) == 3 and seen.isdisjoint(page)
        seen.update(page)
        for owner in page:
            index.note_facts(owner, None, None, revision=next_hint_revision())
        now += 1

    assert seen == set(broken)
    assert priority(4) == [due_owner]

    # 修复数据后，完整事实使原 deadline 恢复参与到期前沿。
    repaired = broken[-1]
    index.note_facts(repaired, False, False, revision=next_hint_revision())
    assert priority(1) == [repaired]


@pytest.mark.parametrize("owner", [("local", "main", "main"), ("feishu", "user", "rollback")])
def test_owner_activity_indexes_preserve_legacy_projection_and_writes(tmp_path, owner):
    path = tmp_path / "activity.sqlite3"
    with closing(sqlite3.connect(path)) as legacy, legacy:
        legacy.execute("""CREATE TABLE owner_activity (
            provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
            next_wake_at REAL, next_job_due_at REAL, next_maintenance_at REAL,
            hard_facts INTEGER, soft_facts INTEGER,
            facts_revision INTEGER NOT NULL DEFAULT 0, facts_checked_at REAL,
            last_activity_at REAL, PRIMARY KEY(provider, owner_kind, owner_id))""")
        legacy.execute("INSERT INTO owner_activity VALUES (?,?,?,100,NULL,NULL,0,0,1,80,NULL)", owner)
        columns = legacy.execute("PRAGMA table_info(owner_activity)").fetchall()
        version = legacy.execute("PRAGMA user_version").fetchone()

    upgraded = OwnerActivityIndex(path)
    assert upgraded.priority_owners(now=100, facts_before=40, limit=1) == [owner]

    with closing(sqlite3.connect(path)) as legacy, legacy:
        assert legacy.execute("PRAGMA table_info(owner_activity)").fetchall() == columns
        assert legacy.execute("PRAGMA user_version").fetchone() == version
        legacy.execute("""UPDATE owner_activity SET next_wake_at=200
            WHERE provider=? AND owner_kind=? AND owner_id=?""", owner)

    assert upgraded.priority_owners(now=199, facts_before=40, limit=1) == []
    assert upgraded.priority_owners(now=200, facts_before=40, limit=1) == [owner]
