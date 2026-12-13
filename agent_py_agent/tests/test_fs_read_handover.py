"""只读预算应交还其调用方；归档只接受受信 Home 的别名，不解析其下任意父链。"""
from __future__ import annotations

import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.provider_transient_auto_resume import (
    _raise_unless_provider_transient,
)
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.concurrency import interrupt
from agent_py_agent.agent.contracts.provider_error_classifier import (
    ProviderFailureReason,
    classify_provider_error,
)
from agent_py_agent.agent.gateway_parts import standalone_runtime_inventory as inventory
from agent_py_agent.agent.gateway_parts import standalone_stop_writer as writer
from agent_py_agent.agent.io import readonly_sqlite as reader
from agent_py_agent.agent.memory_archive import storage
from agent_py_agent.agent.runtime_db import operations, recovery_guard
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture(params=["local/main", "providers/feishu/users/fixture"])
def owner(tmp_path, request):
    path = tmp_path / "home" / "owners" / request.param
    path.mkdir(parents=True, mode=0o700)
    return SimpleNamespace(owner_id=request.param, home_dir=path)


@pytest.mark.parametrize("failure", ["deadline", "early_deadline", "unreadable"])
def test_stop_writer_defers_only_the_expired_inventory_read(owner, monkeypatch, failure):
    with closing(sqlite3.connect(owner.home_dir / "runtime.db")) as db:
        db.execute("CREATE TABLE sample(v)")
    cutoff = time.monotonic() + 60
    now = cutoff - 1

    def budget(deadline):
        nonlocal now
        assert deadline == pytest.approx(cutoff)
        if failure != "early_deadline":
            now = cutoff + 1
        if failure == "unreadable":
            raise PermissionError("synthetic read refusal")
        raise BlockingIOError("synthetic read deadline")

    monkeypatch.setattr(inventory, "gateway_cleanup_deadline", lambda: cutoff + inventory._POLL_SECONDS)
    monkeypatch.setattr(inventory, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(reader, "check_io_deadline", budget)
    monkeypatch.setattr(writer, "prepare_standalone_read_facilities",
                        lambda _: inventory.runtime_responsibility_snapshot(owner, prepare_read_facilities=True))
    reason = "stop_inventory_deadline" if failure == "deadline" else "stop_sources_unreadable"
    assert writer._stop_sources(None, owner.home_dir) == (None, [{"reason": reason, "ref": "canonical_sources"}])


def test_model_read_releases_the_lease_and_retries_only_within_the_outer_budget(owner, monkeypatch):
    path = owner.home_dir / "runtime.db"
    RuntimeRepository(path)
    repo = RuntimeRepository(path, read_only=True)
    waits, attempts = [], []
    deadline = time.monotonic() + 60
    check = reader.check_io_deadline

    def slice_check(cutoff):
        if len(attempts) == 1:
            assert cutoff is not None and cutoff < deadline
            raise BlockingIOError("synthetic slice deadline")
        check(cutoff)

    def wait(delay, **_):
        assert recovery_guard.model_read_timeout_ms() is None
        waits.append(delay)

    def read():
        attempts.append(recovery_guard.model_read_timeout_ms())
        with repo._runtime_connection() as db:
            return db.execute("SELECT 1").fetchone()[0]

    monkeypatch.setattr(reader, "check_io_deadline", slice_check)
    monkeypatch.setattr(interrupt, "wait_interruptibly", wait)
    assert operations.verify_model_read(read, deadline) == 1
    assert len(attempts) == 2 and all(ms and ms <= 250 for ms in attempts)
    assert len(waits) == 1 and waits[0] > 0 and recovery_guard.model_read_timeout_ms() is None


@pytest.mark.parametrize("reason,retryable", [
    ("projection_read_deadline", True), ("sqlite_read_busy", True),
    ("projection_read_deadline", False), ("projection_generation_changed", True),
])
def test_local_query_facts_never_start_provider_recovery(monkeypatch, reason, retryable):
    issue = reader.ProjectionReadUnavailableError(
        "local projection deadline", reason=reason, retryable=retryable, effect_outcome="started",
    )
    calls = []

    def read():
        calls.append(1)
        if len(calls) == 1:
            raise issue
        return 7

    monkeypatch.setattr(interrupt, "wait_interruptibly", lambda *a, **kw: None)
    deadline = time.monotonic() + 60
    if retryable and reason in {"projection_read_deadline", "sqlite_read_busy"}:
        assert operations.verify_model_read(read, deadline) == 7 and len(calls) == 2
    else:
        with pytest.raises(reader.ProjectionReadUnavailableError) as caught:
            operations.verify_model_read(read, deadline)
        assert caught.value is issue and len(calls) == 1
    classified = classify_provider_error(issue)
    assert classified.reason is ProviderFailureReason.UNKNOWN and not classified.retryable
    with pytest.raises(reader.ProjectionReadUnavailableError) as caught:
        _raise_unless_provider_transient(issue)
    assert caught.value is issue
    assert classify_provider_error(TimeoutError("remote timeout")).retryable


def test_model_slice_exhaustion_reports_unsent_preflight(monkeypatch):
    deadline = time.monotonic() + 10
    now = deadline - 1

    def read():
        nonlocal now
        now = deadline
        raise reader.ProjectionReadUnavailableError(
            "projection_read_deadline", reason="projection_read_deadline", retryable=True, effect_outcome="started",
        )

    monkeypatch.setattr(operations, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(recovery_guard.RuntimeDatabaseDeferred) as caught:
        operations.verify_model_read(read, deadline)
    assert caught.value.error_code == "MODEL_PREFLIGHT_TIMEOUT"
    assert caught.value.effect_outcome == "not_started" and not caught.value.retryable
    assert not classify_provider_error(caught.value).retryable


@pytest.mark.skipif(not storage._ARCHIVE_FD_ACCESS, reason="requires descriptor-based tightening")
@pytest.mark.parametrize("configured", [True, False])
def test_archive_tightens_only_beneath_the_verified_home(owner, tmp_path, monkeypatch, configured):
    home = tmp_path / "home"
    archive = owner.home_dir / "memory_archive"
    archive.mkdir()
    archive.chmod(0o755)
    leaf = archive / "item.json"
    leaf.write_text("{}")
    leaf.chmod(0o644)
    marker = owner.home_dir / ".memory_archive.permissions-verified.json"
    alias = tmp_path / "configured"
    logical = alias / archive.relative_to(home)
    resolve, observe, open_directory = Path.resolve, Path.stat, storage.open_verified_nofollow_directory

    # 只模拟配置根的别名与拒绝；实际文件均在本次普通目录里，不创建链接。
    def resolve_home(path, *args, **kwargs):
        if path == alias and configured:
            return home
        assert not path.is_relative_to(alias)
        return resolve(path, *args, **kwargs)

    def inspect(path, *args, **kwargs):
        if path in (alias, logical):
            path = home if path == alias else archive
        return observe(path, *args, **kwargs)

    def open_root(path):
        if path == logical:
            raise NoFollowPathError("mock unverified ancestor")
        assert path == archive and configured
        return open_directory(path)

    monkeypatch.setenv("MY_AGENT_HOME", str(alias if configured else tmp_path))
    monkeypatch.setattr(Path, "resolve", resolve_home)
    monkeypatch.setattr(Path, "stat", inspect)
    monkeypatch.setattr(storage, "open_verified_nofollow_directory", open_root)
    result = storage.tighten_memory_archive_permissions(logical)
    modes = stat.S_IMODE(archive.stat().st_mode), stat.S_IMODE(leaf.stat().st_mode)
    if configured:
        assert result["failed_count"] == 0 and result["tightened_count"] == 2
        assert modes == (0o700, 0o600) and marker.is_file()
        monkeypatch.setattr(storage, "_tighten_tree", lambda *a, **kw: pytest.fail("verified tree rescanned"))
        assert storage.tighten_memory_archive_permissions(logical)["failed_count"] == 0
    else:
        assert result["failed_count"] and not result["tightened_count"]
        assert modes == (0o755, 0o644) and not marker.exists()
