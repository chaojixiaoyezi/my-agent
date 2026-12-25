"""什么也没发生时少去看磁盘：请求来了照样当场看见。"""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as controls
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.restart_service import restart_request_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops, gateway_process

KEPT_VIEW = False


@pytest.fixture()
def paths(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    return paths


@pytest.mark.skipif(os.name == "nt", reason="Windows 上每次都看")
def test_the_main_loop_asks_for_the_request_files_only_after_the_folder_changed(paths, monkeypatch):
    asked, lexists = [], os.path.lexists
    monkeypatch.setattr(gateway_process.os.path, "lexists", lambda name: asked.append(name) or lexists(name))
    watch = gateway_process._RequestFilesWatch(paths)

    def quiet():
        time.sleep(2 * gateway_process._FOLDER_TICK_SECONDS)
        found = watch.waiting()
        asked.clear()
        return not found and not watch.waiting() and asked == []

    assert quiet()
    (paths.root / "heartbeat").touch()  # 别的文件变了：去看，没有请求；刚变过的那一刻不算看清了，下一拍还看
    assert not watch.waiting() and asked and quiet()
    for request in (paths.stop_request, restart_request_path(paths)):
        request.write_text("{}", encoding="utf-8")
        assert watch.waiting() and watch.waiting()  # 请求文件还在，每一拍都报
        request.unlink()
        assert quiet()


def test_a_request_that_arrives_in_the_same_instant_as_another_change_is_still_seen(paths, monkeypatch):
    watch, before = gateway_process._RequestFilesWatch(paths), os.stat(paths.root)
    # 看的那一刻就在上一次变化之后一毫秒；机器再慢，这个测试说的也是同一瞬间。
    monkeypatch.setattr(gateway_process.time, "time_ns", lambda: max(before.st_mtime_ns, before.st_ctime_ns) + 1_000_000)
    assert not watch.waiting()
    paths.stop_request.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(gateway_process.os, "stat", lambda *_a, **_k: before)  # 时间还停在同一格
    assert watch.waiting()


def test_rows_written_by_another_process_wake_a_waiting_recovery_lane(paths):
    lanes = SimpleNamespace(_dispatcher=SimpleNamespace(paths=paths))
    lanes._recovery_directories = lambda site: gateway_loops._DispatcherMaintenanceLanes._recovery_directories(lanes, site)
    stamp = gateway_loops._DispatcherMaintenanceLanes._recovery_database_stamp
    first = stamp(lanes, gateway_loops._RECONCILE_SITE)
    assert first is not None and stamp(lanes, gateway_loops._RECONCILE_SITE) == first
    terminal = stamp(lanes, gateway_loops._PROJECTION_SITE)
    kept_files.write(paths.root / "input_receipts" / "external.json", b"{}")
    assert stamp(lanes, gateway_loops._RECONCILE_SITE) != first
    assert stamp(lanes, gateway_loops._PROJECTION_SITE) == terminal


def test_recovery_lanes_do_not_look_into_folders_whose_content_is_kept_as_rows(paths, monkeypatch):
    seen = []
    original = gateway_loops._maintenance_directory_stamp
    monkeypatch.setattr(gateway_loops, "_maintenance_directory_stamp", lambda path: seen.append(path) or original(path))
    lanes = SimpleNamespace(_dispatcher=SimpleNamespace(paths=paths))
    lanes._recovery_directories = lambda site: gateway_loops._DispatcherMaintenanceLanes._recovery_directories(lanes, site)
    stamp = gateway_loops._DispatcherMaintenanceLanes._recovery_idle_stamp
    for site in (gateway_loops._RECONCILE_SITE, gateway_loops._PROJECTION_SITE):
        first = stamp(lanes, site)
        assert first is not None and stamp(lanes, site) == first
    assert seen == []
    monkeypatch.setattr(kept_files, "_WRITABLE_PROCESS", False)  # 还没搬进库的，照旧看文件夹
    before = stamp(lanes, gateway_loops._RECONCILE_SITE)
    assert len(seen) == 4
    (paths.root / "input_receipts").mkdir()
    assert stamp(lanes, gateway_loops._RECONCILE_SITE) != before


def test_no_control_receipts_costs_one_look_and_a_new_one_is_found(paths, monkeypatch):
    opened, original = [], controls.open_directory_beneath
    monkeypatch.setattr(controls, "open_directory_beneath", lambda *a, **k: opened.append(a) or original(*a, **k))
    nothing = controls.prune_terminal_control_operations(paths, now=1000.0, retention_days=1)
    assert opened == [] and nothing["examined"] == 0 and nothing["budget_exhausted"] is False
    (paths.root / "control_operations").mkdir()
    controls.prune_terminal_control_operations(paths, now=1000.0, retention_days=1)
    assert opened or not controls.nofollow_fs._supports_dir_fd()
    assert isinstance(paths.root, Path)
