"""普通 owner：40ms 开库已超过 35ms 整理片，余下一个真实原子步骤后就让位。"""
import json
import time
from datetime import UTC, datetime

import pytest

from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.fts_upgrade import fts_upgrade_tick_scope
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.tests.support.slice_clock import slice_clock
from agent_py_agent.tests.test_fr_ls_derived_projection_big_store import _note_rows
from agent_py_agent.tests.test_storage_enabled import home as home
from agent_py_agent.tests.test_storage_lane_throughput import _publish_owner_witness


def _cursor(store):
    with store._passive_connection() as db:
        row = db.execute("SELECT value FROM metadata WHERE key='derived_scan_cursor'").fetchone()
        return json.loads(row[0]) if row else {}


@pytest.mark.parametrize("row_ms", (0, 9), ids=("fast_rows", "one_row_spends_transaction"))
def test_slow_open_commits_one_unit_then_yields(home, monkeypatch, row_ms):
    root = home / "owners/local/main"
    _publish_owner_witness(root)
    store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db", enable_fts=False)
    _note_rows(store, 258)
    clock = slice_clock(monkeypatch, maintenance, records)
    opened = records._ProjectionStore.__init__

    def slow_open(self, path):
        opened(self, path)
        clock.now += .040

    index_row = records._derived_step_index_row

    def charge_actual_row(*args, **kwargs):
        index_row(*args, **kwargs)
        clock.now += row_ms / 1000

    monkeypatch.setattr(records, "_derived_step_index_row", charge_actual_row)
    monkeypatch.setattr(records._ProjectionStore, "__init__", slow_open)
    now = datetime.now(UTC)
    with fts_upgrade_tick_scope(deadline=time.monotonic() + 30):
        first = maintenance._prune_local_store_derived_records(root, now=now, index_only=True)
    assert first.get("reset_step") and not first["deleted_ids"], first
    assert _cursor(store)["position"] == 0
    position = 0
    expected = [1] * 258 if row_ms else [96, 96, 66]
    for rows in expected:
        with fts_upgrade_tick_scope(deadline=time.monotonic() + 30):
            step = maintenance._prune_local_store_derived_records(root, now=now, index_only=True)
        position += rows
        assert step["scanned"] == rows and not step["deleted_ids"], step
        assert _cursor(store)["position"] == position
    with store._passive_connection() as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 258
        assert not records._projection_ready(db, None)
    print(f"慢开库：1次提交初始续点，{len(expected)}次原事务前进258行，原记录258条，未发布、未删除")


def test_foreground_revokes_even_the_first_unit(home, monkeypatch):
    root = home / "owners/local/main"
    _publish_owner_witness(root)
    store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db", enable_fts=False)
    _note_rows(store, 258)
    from agent_py_agent.agent.user_space import storage_migration

    opened = records._ProjectionStore.__init__

    def foreground_arrived(self, path):
        opened(self, path)
        storage_migration.note_foreground_start()
        storage_migration.note_foreground_end()

    monkeypatch.setattr(records._ProjectionStore, "__init__", foreground_arrived)
    with fts_upgrade_tick_scope(deadline=time.monotonic() + 30):
        result = maintenance._prune_local_store_derived_records(root, now=datetime.now(UTC), index_only=True)
    assert not result["scanned"] and not result["deleted_ids"]
    assert not _cursor(store)
