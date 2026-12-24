from __future__ import annotations

import errno
import json
import os
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)

_NOW = 1_000_000.0
_WORKSPACES = "workspace/runtime/workspaces"
_DATABASE = "data/local_store.sqlite3"


@pytest.fixture
def owned_home(tmp_path):
    return ensure_my_agent_home(tmp_path / "synthetic-home")


def _reported_errno(error, *, number, relative, home):
    assert "errno" in error and error["errno"] == number
    assert error["path"] == relative
    assert str(home) not in json.dumps(error)


def _fail_lstat(monkeypatch, target, number):
    original = os.lstat
    cause = OSError(number, os.strerror(number), str(target))

    def broken_leaf(path, *args, **kwargs):
        if path == target:
            raise cause
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", broken_leaf)


@pytest.mark.parametrize("number", [errno.EIO, errno.EACCES])
def test_workspace_scan_receipt_reports_original_errno_and_relative_directory(owned_home, monkeypatch, number):
    home = owned_home.owner_home_dir
    workspaces = home / _WORKSPACES
    workspaces.mkdir(parents=True, exist_ok=True)
    original = os.scandir
    cause = OSError(number, os.strerror(number), str(workspaces))

    def failed_listing(path):
        if path == workspaces:
            raise cause
        return original(path)

    cursor = {"after": "", "pending": []}
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", failed_listing)
        result = maintenance._prune_local_store_derived_records(
            home, now=datetime.fromtimestamp(_NOW, timezone.utc), cursor=cursor,
        )
    assert result["executed"] is False and result["reason"] == "error"
    assert result["partial"] is True and result["cursor"] == cursor
    assert result["counts_complete"] is False
    error, = result["discovery_errors"]
    assert error["source"] == "workspace_scan" and error["error_type"] == type(cause).__name__
    _reported_errno(error, number=number, relative=_WORKSPACES, home=home)


@pytest.mark.parametrize("number", [errno.EIO, errno.EACCES])
def test_pending_candidate_receipt_reports_errno_without_discarding_resume(owned_home, monkeypatch, number):
    home = owned_home.owner_home_dir
    target = home / _DATABASE
    LocalStore(target)
    original = target.read_bytes()
    cursor = {"mode": "pending", "after": "", "pending": [_DATABASE]}
    with monkeypatch.context() as patch:
        _fail_lstat(patch, target, number)
        result = maintenance._maintain_local_store_events(owned_home, now=_NOW, cursor=cursor)
    assert result["executed"] is False and result["counts_complete"] is False
    assert result["partial"] is True and result["cursor"] == cursor
    error, = result["discovery_errors"]
    assert error["source"] == _DATABASE
    assert error["error_type"] == ("PermissionError" if number == errno.EACCES else "OSError")
    _reported_errno(error, number=number, relative=_DATABASE, home=home)
    assert target.read_bytes() == original


@pytest.mark.parametrize("number", [errno.EIO, errno.EACCES])
def test_lane_candidate_receipt_reports_errno_without_marking_scan_complete(owned_home, monkeypatch, number):
    home = owned_home.owner_home_dir
    target = home / _DATABASE
    LocalStore(target)
    original = target.read_bytes()
    request = StorageLaneRequest(
        kind="local_events", home=owned_home, now=_NOW, cursor={},
        budget=StorageLaneBudget(max_items=10, max_bytes=4096, deadline=None),
        legal_hold=False, include_global_indexes=False, pressure=None, commit=None,
    )
    with monkeypatch.context() as patch:
        _fail_lstat(patch, target, number)
        report = validate_lane_receipt(maintenance.maintain_owner_local_events_lane(request))
    assert report["complete"] is False and report["deleted_items"] == 0
    error, = report["errors"]
    assert error["code"] == "local_store_discovery"
    _reported_errno(error, number=number, relative=_DATABASE, home=home)
    assert target.read_bytes() == original


def test_diagnostic_fields_cannot_turn_the_same_retention_work_into_progress():
    original = {
        "maintenance_partial": True,
        "derived_records_pruned": {
            "discovery_errors": [{"source": "workspace_scan", "error_type": "OSError"}],
        },
        "local_store_events_maintenance": {
            "discovery_errors": [{"source": _DATABASE, "error_type": "PermissionError"}],
        },
        "storage_maintenance": {"lane_reports": {
            "local_events": {"errors": [{"code": "local_store_discovery", "path": _DATABASE}]},
            "runtime_history": {"errors": [{"code": "another_error", "path": "runtime.db", "errno": errno.EIO}]},
        }},
    }
    enriched = deepcopy(original)
    enriched["derived_records_pruned"]["discovery_errors"][0].update(errno=errno.EIO, path=_WORKSPACES)
    enriched["local_store_events_maintenance"]["discovery_errors"][0].update(errno=errno.EACCES, path=_DATABASE)
    enriched["storage_maintenance"]["lane_reports"]["local_events"]["errors"][0]["errno"] = errno.EIO
    before = maintenance._partial_progress_token(None, original)

    assert maintenance._partial_progress_token(None, enriched) == before
    maintenance._record_partial_progress(None, enriched, {"maintenance_partial_progress": before}, _NOW)
    assert enriched["maintenance_partial_stalled"] is True

    different_source = deepcopy(enriched)
    different_source["storage_maintenance"]["lane_reports"]["local_events"]["errors"][0]["path"] = "local_store/local.db"
    assert maintenance._partial_progress_token(None, different_source) != before
    unrelated = deepcopy(enriched)
    unrelated["storage_maintenance"]["lane_reports"]["runtime_history"]["errors"][0]["errno"] = errno.EACCES
    assert maintenance._partial_progress_token(None, unrelated) != before
