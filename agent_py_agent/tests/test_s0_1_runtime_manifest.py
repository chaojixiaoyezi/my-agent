"""S0-1：运行时清单与 SQLite WAL-reset 损坏缺陷判定。

部署运行时内嵌 SQLite 3.50.4，处在 WAL-reset 缺陷范围（3.7.0–3.51.2）内；清单必须如实报出版本、
源码标识与告警码，/status 与启动日志都能看到，且 GIL 实际状态不被缓存。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_manifest as manifest_module
from agent_py_agent.cli import gateway_process
from agent_py_agent.tests._gateway_status_sampling import sample_status_once
from agent_py_agent.tests.test_gateway_admission_wait import _paths


@pytest.mark.parametrize("version, fixed", [
    ((3, 7, 0), False),
    ((3, 44, 5), False),
    ((3, 44, 6), True),
    ((3, 45, 0), False),
    ((3, 50, 4), False),
    ((3, 50, 6), False),
    ((3, 50, 7), True),
    ((3, 51, 0), False),
    ((3, 51, 2), False),
    ((3, 51, 3), True),
    ((3, 53, 1), True),
    ((4, 0, 0), True),
])
def test_wal_reset_fix_ranges_follow_mainline_and_backports(version, fixed):
    assert manifest_module.sqlite_wal_reset_fixed(version) is fixed


def test_manifest_reports_loaded_sqlite_facts():
    manifest = manifest_module.runtime_manifest()
    facts = manifest["sqlite"]
    assert facts["version"] == sqlite3.sqlite_version
    assert facts["source_id"] and facts["compile_options"]
    assert facts["wal_reset_fixed"] is manifest_module.sqlite_wal_reset_fixed(sqlite3.sqlite_version_info)
    assert ("sqlite_wal_reset_affected" in manifest["warnings"]) is (not facts["wal_reset_fixed"])
    assert manifest["status"] == ("warning" if manifest["warnings"] else "ok")
    assert manifest["python"]["version"] == ".".join(str(part) for part in sys.version_info[:3])


def test_gil_state_is_read_live_not_cached(monkeypatch):
    monkeypatch.setattr(manifest_module.sys, "_is_gil_enabled", lambda: False, raising=False)
    assert manifest_module.runtime_manifest()["python"]["gil_enabled"] is False
    monkeypatch.setattr(manifest_module.sys, "_is_gil_enabled", lambda: True, raising=False)
    assert manifest_module.runtime_manifest()["python"]["gil_enabled"] is True


def test_status_summary_omits_option_list_and_copies_are_independent():
    summary = manifest_module.runtime_manifest_status()
    assert "compile_options" not in summary["sqlite"]
    assert summary["sqlite"]["compile_option_count"] == len(manifest_module.runtime_manifest()["sqlite"]["compile_options"])
    summary["warnings"].append("caller-mutation")
    assert "caller-mutation" not in manifest_module.runtime_manifest_status()["warnings"]


def _affected_manifest():
    return {
        "python": {"version": "3.14.3"},
        "sqlite": {"version": "3.50.4", "source_id": "fixture", "compile_options": ["THREADSAFE=1"],
                   "compile_options_sha256": "0" * 64, "wal_reset_fixed": False},
        "warnings": ["sqlite_wal_reset_affected"],
    }


def test_startup_log_escalates_to_warning_for_affected_sqlite(monkeypatch, caplog):
    monkeypatch.setattr(manifest_module, "_static_manifest", _affected_manifest)
    # GIL 开启会追加 python_gil_enabled 告警；本例只看 SQLite 告警，固定 GIL 关闭。
    monkeypatch.setattr(manifest_module.sys, "_is_gil_enabled", lambda: False, raising=False)
    with caplog.at_level(logging.INFO, logger=gateway_process.__name__):
        gateway_process._record_runtime_manifest()
    record = next(record for record in caplog.records if hasattr(record, "runtime_manifest"))
    assert record.levelno == logging.WARNING
    assert record.runtime_manifest["warnings"] == ["sqlite_wal_reset_affected"]
    assert "sqlite=3.50.4" in record.getMessage()


def test_startup_log_is_info_when_manifest_is_clean(monkeypatch, caplog, capsys):
    clean = {**_affected_manifest(), "warnings": []}
    monkeypatch.setattr(manifest_module, "_static_manifest", lambda: clean)
    monkeypatch.setattr(manifest_module.sys, "_is_gil_enabled", lambda: False, raising=False)
    with caplog.at_level(logging.INFO, logger=gateway_process.__name__):
        gateway_process._record_runtime_manifest()
    record = next(record for record in caplog.records if hasattr(record, "runtime_manifest"))
    assert record.levelno == logging.INFO and record.runtime_manifest["status"] == "ok"
    # 默认级别会滤掉 INFO，状态行保证启动日志里总有这条事实。
    assert "[gateway-runtime-manifest] python=3.14.3 sqlite=3.50.4 warnings=none" in capsys.readouterr().out


def test_status_page_carries_runtime_manifest(tmp_path):
    paths = _paths(tmp_path)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    sent = []
    sample_status_once(SimpleNamespace(_send_json=lambda status, body: sent.append((status, body))), SimpleNamespace(paths=paths))
    status, body = sent[-1]
    assert status == 200
    assert body["runtime_manifest"]["sqlite"]["version"] == sqlite3.sqlite_version
    assert "compile_options" not in body["runtime_manifest"]["sqlite"]
    json.dumps(body)
