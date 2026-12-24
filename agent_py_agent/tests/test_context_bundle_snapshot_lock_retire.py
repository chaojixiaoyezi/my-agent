"""快照入回收站与历史孤锁共用原试锁协议；实测每片删除量与跨进程游标。"""
from __future__ import annotations

import multiprocessing
import os
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.memory_store import retention_apply, retention_scan_budget
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.user_space import context_bundle, kept_files
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests.test_context_bundle_snapshot_retention import (
    DAY,
    NOW,
    OLD,
    _runtime,
    _set_policy,
    _snapshots_root,
    _trash_containers,
    _trash_payload_for,
    _write_snapshot,
)
from agent_py_agent.tests.test_context_bundle_snapshot_retention import (
    complete_slice_clock as complete_slice_clock,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要 dirfd 和 POSIX 文件锁")
_CURSOR = "snapshot:memory_archive/snapshots/context_bundles"


@pytest.fixture(autouse=True)
def _disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _sidecar(body):
    return body.with_name(body.name + ".lock")


def _old_lock(path, stamp=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    os.utime(path, (stamp, stamp))
    return path


def _service(home):
    return MemoryRetentionService(home_paths=home, candidates=CandidateService(home.owner_memory_candidates_jsonl))


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_commit_retires_only_the_two_original_locks_and_writer_reopens(tmp_path, monkeypatch, provider):
    base, _ = _runtime(tmp_path)
    identity = (OwnerIdentity.local_main() if provider == "local"
                else OwnerIdentity.provider_user("feishu", "snapshot_test"))
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    service = _service(home)

    class FixedDay(date):
        @classmethod
        def today(cls):
            return NOW.date()

    monkeypatch.setattr(context_bundle, "date", FixedDay)
    with kept_files.writable_process_scope(False):
        request = context_bundle.MainContextBundleRequest(
            root=tmp_path, home_paths=home, request_id="req-repeat", user_prompt="测试", created_at=NOW.isoformat())
        first = context_bundle.build_main_context_bundle(request)
        bodies = (Path(first.json_path), Path(first.markdown_path))
        original = {body: body.read_bytes() for body in bodies}
        latest = {}
        for body in bodies:
            copy = body.with_name("latest_context_bundle" + body.suffix)
            for path in (body, _sidecar(body), copy, _sidecar(copy)):
                os.utime(path, (OLD, OLD))
            latest[_sidecar(copy)] = _sidecar(copy).stat().st_ino
        assert {action.path for action in service.plan(now=NOW).actions} == set(bodies)
        assert all(_sidecar(body).exists() for body in bodies)
        result = service.apply(now=NOW, commit_transition=lambda operation: operation())
        assert result.ok and {action.status for action in result.actions} == {"trashed"}
        for body in bodies:
            payload = _trash_payload_for(home, "context_bundle_snapshot", body)
            assert payload and payload.read_bytes() == original[body]
            assert not body.exists() and not _sidecar(body).exists()
        for container in _trash_containers(home, "context_bundle_snapshot"):
            assert (container / "tombstone.json.lock").is_file()
        assert all(path.stat().st_ino == ino for path, ino in latest.items())

        # 调用原发布版未改动的真实入口，不能在测试里手工补建锁。
        again = context_bundle.build_main_context_bundle(request)
        assert (again.json_path, again.markdown_path) == (first.json_path, first.markdown_path)
        for body in bodies:
            assert body.read_bytes() == original[body]
            assert _sidecar(body).is_file()


def _hold_lock(body, pipe):
    with pipe, locked_json_path(body):
        pipe.send("held")
        assert pipe.poll(30) and pipe.recv() == "release"


def test_busy_at_commit_does_not_wait_or_unlink_then_sweep_recovers(tmp_path):
    home, service = _runtime(tmp_path)
    body, _ = _write_snapshot(home, ("2026-01-01", "busy"), OLD)
    lock = _old_lock(_sidecar(body))
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=_hold_lock, args=(body, child))
    worker.start()
    child.close()
    try:
        assert parent.poll(30) and parent.recv() == "held"
        held = lock.stat().st_ino
        result = service.apply(now=NOW)
        assert result.ok and not body.exists() and lock.stat().st_ino == held
        assert service.apply(now=NOW).ok and lock.stat().st_ino == held
        parent.send("release")
    finally:
        parent.close()
        worker.join(35)
    assert worker.exitcode == 0
    assert service.apply(now=NOW).ok and not lock.exists()


def test_interruption_just_after_commit_leaves_recoverable_orphan(tmp_path, monkeypatch):
    home, service = _runtime(tmp_path)
    body, _ = _write_snapshot(home, ("2026-03-01", "interrupted"), OLD)
    lock = _old_lock(_sidecar(body))
    commit = retention_apply._commit_trash

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        commit(*args, **kwargs)
        assert lock.exists() and not body.exists()
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(retention_apply, "_commit_trash", interrupt)
        with pytest.raises(Interrupted):
            service.apply(now=NOW)
    payload = _trash_payload_for(home, "context_bundle_snapshot", body)
    assert payload and payload.is_file() and lock.exists()
    assert _service(home).apply(now=NOW).ok and not lock.exists()
    assert payload.is_file() and (payload.parent / "tombstone.json.lock").is_file()


def _resume_in_fresh_process(root, pipe):
    with pipe, kept_files.writable_process_scope(False):
        service = _service(home_paths(root))
        # 单独进程没有测试时钟；只放宽墙钟，条数和字节仍是生产默认。
        service.config = SimpleNamespace(retention_scan_slice_ms=60_000)
        report = service.apply(now=NOW)
        pipe.send((report.ok, report.scan_partial, [a.path for a in report.actions if a.status == "deleted"]))


def test_200_orphans_share_page_and_resume_in_fresh_process(tmp_path, monkeypatch, capsys):
    home, service = _runtime(tmp_path)
    root = _snapshots_root(home) / "context_bundles"
    locks = [_old_lock(root / f"2026-01-{index // 40 + 1:02d}" /
                       f"req-{index:03d}.{'json' if index % 2 else 'md'}.lock") for index in range(200)]
    page = retention_scan_budget.RETENTION_SCAN_SLICE_ENTRIES
    days = []
    scandir = os.scandir

    def observe(path):
        if isinstance(path, (str, Path)) and Path(path).parent == root:
            days.append(Path(path).name)
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", observe)
        first = service.apply(now=NOW)
    assert first.ok and first.scan_partial
    assert [p for p in locks if not p.exists()] == locks[:page]
    assert set(days) == {p.parent.name for p in locks[:page + 1]}
    saved = retention_scan_budget.load_scan_cursor(home)
    assert saved == first.scan_cursor
    assert saved[_CURSOR]["after"] == str(locks[page - 1].relative_to(root))

    # 在已过窗口加一个旧锁，证明新进程不是假续跑；完整下一轮又不能漏掉它。
    late = _old_lock(locks[0].with_name("late.json.lock"))
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_resume_in_fresh_process, args=(home.root, child))
    worker.start()
    child.close()
    try:
        assert parent.poll(60)
        ok, partial, retired = parent.recv()
    finally:
        parent.close()
        worker.join(60)
    assert worker.exitcode == 0 and ok and not partial
    assert retired == locks[page:] and len(retired) <= page
    assert not any(p.exists() for p in locks) and late.exists()
    assert _CURSOR not in retention_scan_budget.load_scan_cursor(home)
    assert _service(home).apply(now=NOW).ok and not late.exists()
    with capsys.disabled():
        print(f"snapshot orphan pages: {page}, {len(retired)}; first day listings={len(days)}; late=1")


def test_scope_age_links_legal_hold_and_read_only_plan(tmp_path):
    home, service = _runtime(tmp_path)
    root = _snapshots_root(home) / "context_bundles"
    day = root / "2026-01-01"
    eligible = _old_lock(day / "orphan.md.lock")
    keep = [_old_lock(day / name) for name in (
        "latest_context_bundle.json.lock", "latest_context_bundle.md.lock", "req.json.lock",
        "live.md.lock", "unknown.lock", "bad.name.json.lock", "linked.md.lock",
    )]
    (day / "req.json").write_text("{}")
    (day / "live.md").write_text("keep")
    os.link(day / "linked.md.lock", day / "alias.md.lock")
    (day / "sym.json.lock").symlink_to(day / "linked.md.lock")
    keep += [day / "alias.md.lock", day / "sym.json.lock",
             _old_lock(day / "recent.json.lock", NOW.timestamp() - DAY + 1),
             _old_lock(root / "not-a-date" / "req.json.lock"),
             _old_lock(day / "nested" / "req.json.lock"),
             _old_lock(root / "req.json.lock"),
             _old_lock(root.parent / "tool_manifests" / "unowned.json.lock")]
    before = {p: p.lstat().st_ino for p in keep}
    _set_policy(home, legal_hold=True)
    assert service.apply(now=NOW).legal_hold and eligible.exists()
    _set_policy(home, legal_hold=False)
    preview = service.plan(now=NOW)
    assert eligible.exists() and {a.path for a in preview.actions} == {eligible}
    result = service.apply(now=NOW)
    assert result.applied and not eligible.exists()
    assert all(p.lstat().st_ino == ino for p, ino in before.items())


def test_recent_lock_survives_move_until_its_own_grace_period(tmp_path):
    home, service = _runtime(tmp_path)
    body, _ = _write_snapshot(home, ("2026-01-01", "young"), OLD)
    lock = _old_lock(_sidecar(body), NOW.timestamp() - DAY + 1)
    assert service.apply(now=NOW).ok and not body.exists() and lock.exists()
    assert service.apply(now=NOW + timedelta(seconds=2)).ok and not lock.exists()


@pytest.mark.parametrize("change", ["age", "body", "identity", "parent"])
def test_lock_rechecked_after_nonblocking_flock(tmp_path, monkeypatch, change):
    home, service = _runtime(tmp_path)
    day = _snapshots_root(home) / "context_bundles" / "2026-01-01"
    lock = _old_lock(day / "retry.md.lock")
    inode = lock.stat().st_ino
    original = gateway_io._try_flock_exclusive
    seen = []

    def during_try(handle):
        acquired = original(handle)
        if acquired and os.fstat(handle.fileno()).st_ino == inode:
            seen.append(inode)
            if change == "age":
                lock.touch()
            elif change == "body":
                (day / "retry.md").write_text("new")
            elif change == "parent":
                day.rename(day.with_name("previous"))
                _old_lock(lock)
            else:
                lock.rename(day / "previous")
                _old_lock(lock)
        return acquired

    monkeypatch.setattr(gateway_io, "_try_flock_exclusive", during_try)
    assert service.apply(now=NOW).ok and lock.exists()
    assert seen == [inode]
    if change == "parent":
        assert (day.with_name("previous") / lock.name).stat().st_ino == inode


def test_commit_failure_restores_body_without_retiring_lock(tmp_path, monkeypatch):
    home, service = _runtime(tmp_path)
    body, _ = _write_snapshot(home, ("2026-01-01", "failed"), OLD)
    lock = _old_lock(_sidecar(body))

    def fail(*args, **kwargs):
        raise OSError("synthetic commit failure")

    monkeypatch.setattr(retention_apply, "_commit_trash", fail)
    assert not service.apply(now=NOW).ok
    assert lock.exists() and body.exists()
