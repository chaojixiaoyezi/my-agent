"""60-TUI 2026-11-27 item 7c：global_index 分拍压缩暂存（.stage.sqlite3/.stage.jsonl）不再泄漏。"""
import json
import os
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.user_space import home_index_compact as compact
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget

pytestmark = pytest.mark.skipif(compact.fcntl is None, reason="POSIX flock required")
_OLD_SECONDS = compact.COMPACT_COOLDOWN_SECONDS + 3600


def _index(tmp_path, rows=40):
    home = replace(home_paths(tmp_path / "home"), owner_id="local/main")
    path = home.global_index_active_tasks_jsonl
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(dict(owner_id="local/main", task_id=str(n % 5), status=str(n))) + "\n"
                            for n in range(rows)))
    return home, path


def _stages(path):
    return sorted(p.name for p in path.parent.iterdir() if ".stage." in p.name)


def _age(*paths):
    old = time.time() - _OLD_SECONDS
    for item in paths:
        os.utime(item, (old, old))


def _orphan(path, token, *, old=True):
    staging = path.with_name(f".{path.name}.{token}.stage.sqlite3")
    output = path.with_name(f".{path.name}.{token}.stage.jsonl")
    staging.write_bytes(b"x")
    output.write_bytes(b"y")
    if old:
        _age(staging, output)
    return staging, output


def test_fresh_page_exception_discards_its_own_stage(tmp_path, monkeypatch):
    _home, path = _index(tmp_path)

    def refuse(*_args, **_kwargs):
        raise OSError("sqlite capacity refused")

    monkeypatch.setattr("agent_py_agent.agent.io.sqlite_pool.open_budgeted_sqlite", refuse)
    with pytest.raises(OSError):
        compact.compact_index_page(path, cursor={}, budget=StorageLaneBudget(7, 2048, None))
    assert _stages(path) == []


def test_resumed_page_exception_keeps_stage_for_retry_then_completes(tmp_path, monkeypatch):
    _home, path = _index(tmp_path)
    first = compact.compact_index_page(path, cursor={}, budget=StorageLaneBudget(7, 2048, None))
    token = first["cursor"]["token"]
    from agent_py_agent.agent.io import sqlite_pool

    real = sqlite_pool.open_budgeted_sqlite
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError("transient")))
    with pytest.raises(OSError):
        compact.compact_index_page(path, cursor=first["cursor"], budget=StorageLaneBudget(7, 2048, None))
    assert f".{path.name}.{token}.stage.sqlite3" in _stages(path)
    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", real)
    cursor = first["cursor"]
    for _ in range(100):
        receipt = compact.compact_index_page(path, cursor=cursor, budget=StorageLaneBudget(7, 2048, None))
        cursor = receipt["cursor"]
        if receipt["complete"]:
            break
    else:
        raise AssertionError("compaction did not converge")
    assert _stages(path) == []
    assert len(path.read_text().splitlines()) == 5


def test_new_scan_sweeps_abandoned_old_stage_but_spares_recent_one(tmp_path):
    _home, path = _index(tmp_path)
    abandoned = _orphan(path, "a" * 32)
    recent = _orphan(path, "b" * 32, old=False)
    receipt = compact.compact_index_page(path, cursor={}, budget=StorageLaneBudget(7, 2048, None))
    names = _stages(path)
    assert not any(item.exists() for item in abandoned)
    assert all(item.exists() for item in recent)
    assert f".{path.name}.{receipt['cursor']['token']}.stage.sqlite3" in names


def test_sweep_never_deletes_stage_held_by_a_page(tmp_path):
    _home, path = _index(tmp_path)
    staging, output = _orphan(path, "c" * 32)
    lock = path.with_name(f".{path.name}.{'c' * 32}.stage.lock")
    held = compact._hold_stage(lock, staging, create=False)
    assert held is not None
    try:
        _age(staging, output)  # 本拍已 touch；再人为改老，只剩锁在保护
        assert compact._sweep_stale_stages(path) == 0
        assert staging.exists() and output.exists() and lock.exists()
    finally:
        os.close(held)
    assert compact._sweep_stale_stages(path) == 1
    assert not staging.exists() and not output.exists() and not lock.exists()


def test_resumed_cursor_with_swept_stage_restarts_instead_of_scanning_empty_db(tmp_path):
    _home, path = _index(tmp_path)
    first = compact.compact_index_page(path, cursor={}, budget=StorageLaneBudget(7, 2048, None))
    token = first["cursor"]["token"]
    staging = path.with_name(f".{path.name}.{token}.stage.sqlite3")
    _age(staging)
    assert compact._sweep_stale_stages(path) == 1
    receipt = compact.compact_index_page(path, cursor=first["cursor"], budget=StorageLaneBudget(7, 2048, None))
    assert receipt["cursor"] == {}
    assert receipt["deferred_reason"] == "compaction_staging_missing_restart_scan"
    assert _stages(path) == []


def test_periodic_due_check_sweeps_orphans_and_keeps_symlinks(tmp_path):
    home, path = _index(tmp_path)
    abandoned = _orphan(path, "d" * 32)
    decoy = tmp_path / "decoy"
    decoy.write_text("keep")
    link = path.with_name(f".{path.name}.{'e' * 32}.stage.sqlite3")
    link.symlink_to(decoy)
    compact.compact_global_indexes_if_due(home)
    assert not any(item.exists() for item in abandoned)
    assert link.is_symlink() and decoy.read_text() == "keep"
