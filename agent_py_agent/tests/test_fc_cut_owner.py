"""同一用户的普通规划与展示：只使用新建的合成输入。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import put_kept


def _write_sample(path, sequence):
    with kept_files.writable_process_scope():
        put_kept(path, {"sequence": sequence})


def test_kept_schedule_generation_reads_enabled_family_map_once(tmp_path):
    owner = tmp_path / "owners" / "local" / "alice"
    owner.mkdir(parents=True)
    directory = owner / "conversations" / "wake_queue" / "urgent"
    try:
        _write_sample(directory / "first.json", 1)
        with sqlite_wakeup(), patch.object(kept_files, "_probe_family_changes_map",
                                           wraps=kept_files._probe_family_changes_map) as reads:
            stamp = kept_files.probe_dir_generation(directory)
        assert stamp is not None and stamp[0] == 1
        assert reads.call_count == 1
    finally:
        kept_files.close_connections(owner, scope="user")


def test_kept_schedule_generation_sees_committed_change_next_wake(tmp_path):
    owner = tmp_path / "owners" / "local" / "alice"
    owner.mkdir(parents=True)
    directory = owner / "conversations" / "wake_queue" / "normal"
    try:
        _write_sample(directory / "first.json", 1)
        with sqlite_wakeup():
            before = kept_files.probe_dir_generation(directory)
        with ThreadPoolExecutor(max_workers=1) as writer:
            writer.submit(_write_sample, directory / "second.json", 2).result()
        with sqlite_wakeup():
            after = kept_files.probe_dir_generation(directory)
        assert before is not None and after is not None
        assert before[0] == after[0] == 1 and after[3] == before[3] + 1
    finally:
        kept_files.close_connections(owner, scope="user")
