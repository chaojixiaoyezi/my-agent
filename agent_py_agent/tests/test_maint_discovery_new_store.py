"""同一所有者在维护发现期间新建本地库的正向验证。"""

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.memory_store import retention_scan_budget
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.tests.test_maint_discovery_cursor import (
    _NOW_DT,
    _NOW_TS,
    _seed_store,
)
from agent_py_agent.tests.test_maint_discovery_cursor import (
    discovery_owner as discovery_owner,
)


@pytest.mark.parametrize("selection", ["deferred_proof", "advanced_page"])
def test_new_database_in_existing_workspace_is_processed_at_next_eligible_page(discovery_owner, monkeypatch, selection):
    home = discovery_owner
    owner = home.owner_home_dir
    workspaces = owner / "workspace/runtime/workspaces"
    before = ["ws-010"] if selection == "deferred_proof" else [f"ws-{i:03d}" for i in range(3, 11)]
    for name in [*before, "ws-020", "ws-030"]:
        _seed_store(workspaces / name / "local_store/local.db", name)
    late = workspaces / "ws-015/local_store/local.db"
    late.parent.mkdir(parents=True)

    if selection == "deferred_proof":
        def pause_proof(*args):
            raise OSError("synthetic proof not ready")

        with monkeypatch.context() as mp:
            mp.setattr(owner_maintenance, "_derived_refs", pause_proof)
            first = owner_maintenance._prune_local_store_derived_records(owner, now=_NOW_DT)
        assert first["error_message"] == "synthetic proof not ready"
    else:
        first = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS)
    assert first["partial"]
    expired, fresh = _seed_store(late, "ws-015")

    if selection == "deferred_proof":
        # 第一恢复片耗尽既有引用扫描预算；下一片给它完整预算，不依赖宿主的调度速度。
        deadline = retention_scan_budget.RETENTION_SCAN_SLICE_MS / 1000
        ticks = iter((0.0,))
        store = LocalStore(late)
        with monkeypatch.context() as mp:
            mp.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: next(ticks, deadline)))
            deferred = owner_maintenance._prune_local_store_derived_records(owner, now=_NOW_DT, cursor=first["cursor"])
            assert deferred["executed"] is False and deferred["partial"] is True
            assert deferred["reason"] == "error" and deferred["error_type"] == "OSError"
            assert "MEMORY_RETENTION_PIN_SCAN_PENDING" in deferred["error_message"]
            assert "stores" not in deferred and "discovery_errors" not in deferred
            assert deferred["cursor"] == first["cursor"]
            assert store.get_record(expired[0]) is not None and store.get_record(fresh[0]) is not None

            mp.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: deadline))
            step = owner_maintenance._prune_local_store_derived_records(owner, now=_NOW_DT, cursor=deferred["cursor"])
        assert [s["database"] for s in step["stores"]] == [
            str((workspaces / name / "local_store/local.db").relative_to(owner))
            for name in ("ws-010", "ws-015", "ws-020", "ws-030")
        ]
        assert store.get_record(expired[0]) is None and store.get_record(fresh[0]) is not None
    else:
        step = owner_maintenance._maintain_local_store_events(home, now=_NOW_TS + 1, cursor=first["cursor"])
        assert [Path(s["database"]).parts[-3] for s in step["stores"]] == ["ws-015", "ws-020", "ws-030"]
        with sqlite3.connect(late) as conn:
            assert conn.execute("SELECT event_id FROM events WHERE event_type='maint_test'").fetchall() == [
                ("ws-015-ev-recent-0",)
            ]
