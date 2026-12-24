"""什么也没发生时少去看磁盘：请求来了照样当场看见。"""
from __future__ import annotations

import os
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
    assert not watch.waiting() and asked
    asked.clear()
    assert not watch.waiting() and not watch.waiting() and asked == []
    (paths.root / "heartbeat").touch()  # 别的文件变了：去看一次，没有请求
    assert not watch.waiting() and asked
    for request in (paths.stop_request, restart_request_path(paths)):
        request.write_text("{}", encoding="utf-8")
        assert watch.waiting() and watch.waiting()  # 请求文件还在，每一拍都报
        request.unlink()
        assert not watch.waiting() and not watch.waiting()
        asked.clear()
        assert not watch.waiting() and asked == []


def test_recovery_lanes_do_not_look_into_folders_whose_content_is_kept_as_rows(paths, monkeypatch):
    seen = []
    original = gateway_loops._maintenance_directory_stamp
    monkeypatch.setattr(gateway_loops, "_maintenance_directory_stamp", lambda path: seen.append(path) or original(path))
    lanes = SimpleNamespace(_dispatcher=SimpleNamespace(paths=paths))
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
