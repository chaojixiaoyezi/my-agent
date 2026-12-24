"""用正式终态提交、索引回读及两个 owner 作用域验证散件宽限合同。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import (
    EFFECT_GATEWAY_RESTART,
    parameter_registry,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_stage12_gateway_loose_file_packing import _finish, _values


@pytest.fixture(autouse=True)
def _legacy_loose_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture(params=["local/main", "providers/feishu/users/w4-user"])
def paths(tmp_path, request):
    root = tmp_path / "owners" / request.param / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    return gateway_paths_from_root(root)


def _start(paths, grace):
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5, loose_grace_seconds=grace)


def _complete(paths, request_id, completed_at):
    channel = "feishu" if "feishu" in paths.root.parts else "local"
    values = _values(paths, request_id, channel=channel, completed_at=completed_at)
    _finish(paths, request_id, new=True, values=values)


def _assert_loose(paths, request_id, expected):
    name = request_id + ".json"
    assert (paths.terminal / name).is_file() is expected
    assert (paths.responses / name).is_file() is expected
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", name) is not None
    assert segments.lookup_gateway_terminal_segment(paths, "responses", name) is not None


@pytest.mark.parametrize("grace", [0.0, 60.0])
def test_terminal_is_packed_immediately_with_or_without_loose_grace(paths, grace):
    _start(paths, grace)
    now = time.time()
    _complete(paths, "completed", now)
    _assert_loose(paths, "completed", bool(grace))
    with segments._segment_index(paths) as db:
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='gw_seg_cohort'"
        ).fetchone() == ("gw_seg_cohort",)

    if grace:
        segments.pack_completed_gateway_terminal(paths, "poll", now=now + grace - 0.001)
        _assert_loose(paths, "completed", True)
        segments.pack_completed_gateway_terminal(paths, "poll", now=now + grace)
        _assert_loose(paths, "completed", False)


def test_completions_reclaim_at_most_four_due_pairs(paths):
    _start(paths, 60.0)
    now = time.time()
    for i in range(6):
        _complete(paths, f"due-{i}", now)
    _complete(paths, "next", now + 61)
    segments.pack_completed_gateway_terminal(paths, "next", now=now + 60)
    for i in range(6):
        _assert_loose(paths, f"due-{i}", i >= 4)
    _assert_loose(paths, "next", True)
    segments.pack_completed_gateway_terminal(paths, "next", now=now + 60)
    for i in range(6):
        _assert_loose(paths, f"due-{i}", False)


def test_capacity_evicts_oldest_verified_pair_and_deduplicates(paths, monkeypatch):
    monkeypatch.setattr(segments, "_TERMINAL_LOOSE_QUEUE_ENTRIES", 2)
    _start(paths, 60.0)
    now = time.time()
    _complete(paths, "oldest", now)
    _complete(paths, "second", now)
    segments.pack_completed_gateway_terminal(paths, "second", now=now)
    _assert_loose(paths, "oldest", True)
    _complete(paths, "third", now)
    _assert_loose(paths, "oldest", False)
    _assert_loose(paths, "second", True)
    _assert_loose(paths, "third", True)


def test_full_queue_preserves_oldest_when_its_turn_lock_is_busy(paths, monkeypatch):
    monkeypatch.setattr(segments, "_TERMINAL_LOOSE_QUEUE_ENTRIES", 1)
    _start(paths, 60.0)
    now = time.time()
    _complete(paths, "busy-oldest", now)
    original_transition = segments.try_gateway_turn_transition

    @contextmanager
    def reject_oldest(owner, request_id):
        if request_id == "busy-oldest":
            yield False
        else:
            with original_transition(owner, request_id) as acquired:
                yield acquired

    with monkeypatch.context() as contention:
        contention.setattr(segments, "try_gateway_turn_transition", reject_oldest)
        _complete(paths, "overflow", now)
    _assert_loose(paths, "overflow", False)
    _assert_loose(paths, "busy-oldest", True)
    segments.pack_completed_gateway_terminal(paths, "next", now=now + 60)
    _assert_loose(paths, "busy-oldest", False)


def test_startup_seeds_a_single_directory_pass_and_reclaims_without_maintenance(paths, monkeypatch):
    now = time.time()
    _start(paths, 60.0)
    _complete(paths, "left-at-stop", now)
    _assert_loose(paths, "left-at-stop", True)
    with segments._terminal_loose_roots_lock:
        segments._terminal_loose_roots.pop(paths.root)

    scans = []
    real_scandir = segments.os.scandir

    def record_scandir(directory):
        if directory == paths.terminal:
            scans.append(directory)
        return real_scandir(directory)

    monkeypatch.setattr(segments.os, "scandir", record_scandir)
    _start(paths, 60.0)
    _start(paths, 60.0)
    assert scans == [paths.terminal]
    segments.pack_completed_gateway_terminal(paths, "next", now=now + 60)
    _assert_loose(paths, "left-at-stop", False)


def test_startup_policy_busy_preserves_grace_after_sqlite_recovers(paths, monkeypatch):
    _start(paths, 60.0)
    with segments._terminal_loose_roots_lock:
        segments._terminal_loose_roots.pop(paths.root)

    def busy_policy(owner, *, deadline=None):
        raise BlockingIOError("gateway_terminal_segment_index_busy")

    with monkeypatch.context() as sqlite_busy:
        sqlite_busy.setattr(segments, "gateway_terminal_packing_policy", busy_policy)
        with pytest.raises(BlockingIOError, match="gateway_terminal_segment_index_busy"):
            _start(paths, 60.0)

    now = time.time()
    _complete(paths, "after-busy", now)
    _assert_loose(paths, "after-busy", True)
    _start(paths, 60.0)
    segments.pack_completed_gateway_terminal(paths, "next", now=now + 60)
    _assert_loose(paths, "after-busy", False)


def test_config_loader_and_parameter_registry_use_same_grace(tmp_path):
    key = "gateway_terminal_loose_grace_seconds"
    spec = parameter_registry()[key]
    assert spec.default == AgentConfig.gateway_terminal_loose_grace_seconds == 60.0
    assert spec.range == "0-3600"
    assert spec.unit == "秒"
    assert spec.effect == EFFECT_GATEWAY_RESTART
    assert "滚升" in spec.description

    config_path = tmp_path / "agent_config.yaml"
    for value in (0.0, 19.25, 3600.0):
        config_path.write_text(f"{key}: {value}\n", encoding="utf-8")
        assert getattr(load_config(config_path), key) == value
