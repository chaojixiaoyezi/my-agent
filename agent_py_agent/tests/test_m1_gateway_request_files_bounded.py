"""到期终态和旧件巡检共用有界切片，前台占用不能吞掉下一轮。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.io import read_json_snapshot, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.owner_retention import (
    gateway_terminal_exists,
    lookup_sealed_receipt,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.response_renderer import read_gateway_terminal_response_file
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_migration import foreground_activity
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext
from agent_py_agent.tests.test_stage12_gateway_loose_file_packing import _finish, _values

_WEEK = 7 * 86400


@pytest.fixture(params=["local", "feishu"])
def owner(tmp_path, request):
    with kept_files.writable_process_scope(False):
        home = ensure_my_agent_home(tmp_path / "home")
        if request.param == "feishu":
            scoped = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "w4-user"))
            home = home_paths_with_owner(home, scoped)
        paths = gateway_paths_from_root(home.owner_workspace_dir / "runtime/services/gateway")
        paths.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5, loose_grace_seconds=60)
        yield request.param, home, paths


def _submit(owner, key, when, *, success=True, pending=False):
    channel, _, paths = owner
    values = _values(paths, key, channel=channel, completed_at=when)
    _finish(paths, key, new=True, values=values, success=success, settlement_pending=pending)
    projection = (paths.done if success else paths.failed) / f"{key}.json"
    marker = recovery._terminal_projection_marker_path(paths, key)
    assert all(file.is_file() and file.with_suffix(".json.lock").is_file() for file in (projection, marker))
    return projection, marker


def _check_archived(paths, key, originals):
    for path, raw in originals.items():
        assert not path.exists() and not path.with_suffix(".json.lock").exists()
        assert lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) == raw
        assert read_json_snapshot(path).payload == json.loads(raw)
    canonical = paths.terminal / f"{key}.json"
    assert not canonical.exists() and gateway_terminal_exists(paths, canonical.name)
    assert recovery._terminal_projection_marker_matches(paths, canonical)
    response = read_gateway_terminal_response_file(canonical, include_sealed=True, require_exists=True)
    assert response == read_json_snapshot(paths.responses / canonical.name).payload
    assert response["output"] == key and response["ok"] is (key != "failed")


@pytest.mark.parametrize("budget", [1, 4])
def test_due_projection_not_queued_behind_unrelated_loose_sweep(owner, budget):
    _, _, paths = owner
    now = time.time()
    cutoff = now - _WEEK
    assert segments.compact_legacy_gateway_terminal_slice(
        paths, max_ms=5000, now=now, unlink_grace_seconds=_WEEK,
    )["complete"]
    retained = [
        *_submit(owner, "inflight", cutoff - 5),
        *_submit(owner, "pending", cutoff - 4, pending=True),
        *_submit(owner, "boundary", cutoff),
    ]
    write_json_file_atomic(paths.processing / "inflight.json", {"id": "inflight"})
    expected = {}
    for key in ("done", "failed"):
        members = _submit(owner, key, cutoff - 2, success=key == "done")
        expected[key] = {path: path.read_bytes() for path in members}
    # 旧来源明显多于本轮总预算。没有规范终态的孤立响应不能丢，也不能挡住已登记的到期投影。
    for index in range(64):
        write_json_file_atomic(paths.responses / f"orphan-{index}.json", {"id": f"orphan-{index}"})
    reports = []
    for _ in range(10):
        report = segments.compact_legacy_gateway_terminal_slice(
            paths, max_ms=5000, now=now, max_entries=budget, unlink_grace_seconds=_WEEK,
        )
        assert not report["errors"] and 0 < report["scanned_entries"] <= budget, report
        reports.append(report)
        if sum(item["cohort_unlinked"] for item in reports) == 4:
            break
    assert sum(item["cohort_unlinked"] for item in reports) == 4, reports
    assert sum(item["scanned_entries"] for item in reports) > 3
    assert not any(item["complete"] for item in reports)
    for key, originals in expected.items():
        _check_archived(paths, key, originals)
    for path in retained:
        assert path.is_file() and path.with_suffix(".json.lock").is_file()
        assert lookup_sealed_receipt(paths, path.relative_to(paths.root).as_posix()) is None
    assert (paths.terminal / "pending.json").is_file()
    assert (paths.responses / "orphan-0.json").is_file()


def test_foreground_collision_does_not_consume_next_quiet_host_turn(owner, tmp_path, monkeypatch):
    _, home, paths = owner
    config_path = tmp_path / "agent.yaml"
    config_path.write_text("retention_scan_slice_ms: 5000\nowner_maintenance_scan_interval_seconds: 60\n")
    agent = SimpleNamespace(home_paths=home, config=load_config(config_path))
    context = GatewayRunContext(agent=agent, paths=paths, config_path=config_path)
    object.__setattr__(context, "cold_start_ready_event", SimpleNamespace(is_set=lambda: True))
    now = time.monotonic()
    monkeypatch.setattr(gateway_loops, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: now}))
    controller = gateway_loops._GatewayStorageMigrationController(context)
    controller._steady = True
    controller._audit_at = now + 60
    members = _submit(owner, "done", time.time() - _WEEK - 1)
    originals = {path: path.read_bytes() for path in members}
    with foreground_activity():
        assert not controller.tick()
        assert all(path.is_file() for path in originals)
    now += 2
    assert controller.tick()
    _check_archived(paths, "done", originals)
