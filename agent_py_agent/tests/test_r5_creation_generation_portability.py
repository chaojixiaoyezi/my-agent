"""跨平台可移植的子代理创建代次发布回归测试（R5-P1-001）。"""
from __future__ import annotations

import errno
import os
import queue
import threading
from contextlib import nullcontext
from multiprocessing import get_context
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.agent.subagents.coordination import (
    _CREATION_GENERATIONS,
    _CREATION_GENERATIONS_LOCK,
    _guard_path,
    _root_guard_path,
    creation_generation,
    creation_root_sidecars_exist,
    note_creation_commit,
    pinned_creation_generation,
    retire_subagent_creation_root,
    subagent_creation_guard,
    subagent_root_creation_guard,
)
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex


def _open_fd_count() -> int:
    for directory in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(directory):
            return len(os.listdir(directory))
    return 0


def _fail_nofollow_utime(path, times=None, *, ns=None, dir_fd=None, follow_symlinks=True):
    if follow_symlinks is False:
        raise NotImplementedError("utime: follow_symlinks unavailable on this platform")
    raise AssertionError(f"unexpected os.utime call: {path!r}")


def _child_process_create(workspace_str: str, owner_home_str: str, root_id: str) -> str:
    import os as _os

    def _unavailable(*_args, follow_symlinks=True, **_kwargs):
        if follow_symlinks is False:
            raise NotImplementedError("utime: follow_symlinks unavailable on this platform")
        raise AssertionError("unexpected os.utime call in worker")

    _os.utime = _unavailable
    manager = SubAgentManager(Path(workspace_str), owner_home_dir=owner_home_str)
    if root_id:
        with manager.root_creation_guard(root_id):
            created = manager.create_run(goal="跨进程根创建", root_id=root_id)
    else:
        created = manager.create_run(goal="跨进程普通创建")
    return created.id


def _child_process_entry(workspace_str: str, owner_home_str: str, root_id: str, out_queue) -> None:
    try:
        task_id = _child_process_create(workspace_str, owner_home_str, root_id)
        out_queue.put(("ok", task_id))
    except BaseException as exc:
        out_queue.put(("err", f"{type(exc).__name__}: {exc}"))


def _manager(tmp_path: Path) -> SubAgentManager:
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    manager.persistence.open_subagent_stores()
    return manager


def test_ordinary_create_run_publishes_portable_generation_when_nofollow_utime_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(tmp_path)
    workspace = manager.workspace
    workspace.mkdir(parents=True, exist_ok=True)

    before_entries = set(workspace.iterdir())
    before_ws = creation_generation(workspace)
    before_root = creation_generation(workspace, root_id="root-observer")
    assert len(before_ws) == 2 and before_ws[1] is None
    assert len(before_root) == 3 and before_root[1] is None and before_root[2] is None
    assert set(workspace.iterdir()) == before_entries, "只读 creation_generation 不得创建任何文件"

    # 首次空事务和嵌套空事务均不推进代次、不写出逻辑标记
    with subagent_creation_guard(workspace):
        with subagent_creation_guard(workspace):
            pass
    assert creation_generation(workspace) == before_ws
    assert not _guard_path(workspace).exists()
    lock_file = Path(f"{_guard_path(workspace)}.lock")
    lock_ino_before = lock_file.stat().st_ino

    monkeypatch.setattr(os, "utime", _fail_nofollow_utime)
    fd_before = _open_fd_count()

    created = manager.create_run(goal="验证可移植普通创建代次")
    assert isinstance(created, SubAgentTask)

    # 逻辑锚点与排他标记均已持久化，活 .lock inode 保持不变
    assert _guard_path(workspace).is_file()
    assert _guard_path(workspace).with_name(".creation-exclusive-generation.lock").is_file()
    assert lock_file.stat().st_ino == lock_ino_before

    after_ws = creation_generation(workspace)
    after_root = creation_generation(workspace, root_id="root-observer")
    assert after_ws[0] > before_ws[0]
    assert after_ws[1] is not None and after_ws[1] != before_ws[1]
    assert after_root[2] is not None and after_root[2] != before_root[2]

    # 新实例加载规范任务与索引行完整一致
    fresh = _manager(tmp_path)
    loaded = fresh.load(created.id)
    assert loaded.id == created.id and loaded.goal == "验证可移植普通创建代次"
    with SubagentRunIndex(workspace, read_only=True).connect() as db:
        row = db.execute("SELECT run_id, active, pending FROM runs WHERE run_id=?", (created.id,)).fetchone()
    assert row == (created.id, 1, 0)

    # 再次空事务不产生额外代次跃迁
    with subagent_creation_guard(workspace):
        pass
    assert creation_generation(workspace) == after_ws
    assert _open_fd_count() - fd_before <= 2


def test_root_guard_create_run_publishes_portable_markers_and_preserves_unrelated_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(tmp_path)
    workspace = manager.workspace
    workspace.mkdir(parents=True, exist_ok=True)

    before_ws = creation_generation(workspace)
    before_a = creation_generation(workspace, root_id="root-a")
    before_b = creation_generation(workspace, root_id="root-b")
    assert before_a == (before_a[0], None, None)
    assert before_b == (before_b[0], None, None)

    # 首次空根事务不推进代次
    with subagent_root_creation_guard(workspace, "root-a"):
        with subagent_root_creation_guard(workspace, "root-a"):
            pass
    assert creation_generation(workspace, root_id="root-a") == before_a
    assert creation_generation(workspace) == before_ws
    root_lock = _root_guard_path(workspace, "root-a").with_suffix(".lock")
    root_lock_ino = root_lock.stat().st_ino

    monkeypatch.setattr(os, "utime", _fail_nofollow_utime)

    with manager.root_creation_guard("root-a"):
        created = manager.create_run(goal="验证根级可移植创建代次", root_id="root-a")
        assert isinstance(created, SubAgentTask)

    assert _root_guard_path(workspace, "root-a").is_file()
    assert _guard_path(workspace).is_file()
    assert root_lock.stat().st_ino == root_lock_ino

    after_ws = creation_generation(workspace)
    after_a = creation_generation(workspace, root_id="root-a")
    after_b = creation_generation(workspace, root_id="root-b")
    assert after_a[0] > before_a[0] and after_a[1] is not None and after_a[1] != before_a[1]
    assert after_ws[0] > before_ws[0] and after_ws[1] is not None and after_ws[1] != before_ws[1]
    assert after_b == before_b, "提交 root-a 不得使无关根 root-b 的准备失效"

    fresh = _manager(tmp_path)
    assert fresh.load(created.id).id == created.id
    with SubagentRunIndex(workspace, read_only=True).connect() as db:
        row = db.execute("SELECT run_id, active, pending FROM runs WHERE run_id=?", (created.id,)).fetchone()
        member = db.execute(
            "SELECT scope_id, run_id FROM membership WHERE scope_id=? AND run_id=?",
            ("root-a", created.id),
        ).fetchone()
    assert row == (created.id, 1, 0)
    assert member == ("root-a", created.id)


def test_independent_roots_commit_concurrently_without_serializing_and_keep_lock_inodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if json_io.fcntl is None:
        pytest.skip("此平台的项目共享锁使用安全排他降级")
    monkeypatch.setattr(os, "utime", _fail_nofollow_utime)
    workspace = tmp_path / "runs"
    workspace.mkdir(parents=True, exist_ok=True)
    both_inside = threading.Barrier(2, timeout=5)
    errors: queue.Queue[BaseException] = queue.Queue()

    def worker(root_id: str) -> None:
        try:
            with subagent_root_creation_guard(workspace, root_id):
                both_inside.wait()
                note_creation_commit(workspace)
        except BaseException as exc:
            errors.put(exc)

    before_ws = creation_generation(workspace)
    threads = [threading.Thread(target=worker, args=(rid,)) for rid in ("root-par-1", "root-par-2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert errors.empty(), f"concurrent root commits failed: {errors.get()}"
    assert _root_guard_path(workspace, "root-par-1").is_file()
    assert _root_guard_path(workspace, "root-par-2").is_file()
    assert _guard_path(workspace).is_file()
    assert creation_generation(workspace)[1] != before_ws[1]


@pytest.mark.parametrize("root_id", ["", "root-xproc"])
def test_independent_process_observes_generation_invalidation_without_nofollow_utime(
    tmp_path: Path, root_id: str,
) -> None:
    workspace = tmp_path / "runs"
    owner = tmp_path / "owner"
    workspace.mkdir(parents=True, exist_ok=True)

    before_ws = creation_generation(workspace)
    before_root = creation_generation(workspace, root_id=root_id) if root_id else None

    ctx = get_context("spawn")
    out_queue = ctx.Queue()
    proc = ctx.Process(
        target=_child_process_entry,
        args=(str(workspace), str(owner), root_id, out_queue),
    )
    proc.start()
    try:
        status, payload = out_queue.get(timeout=30)
    finally:
        proc.join(timeout=10)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
        out_queue.close()
    assert proc.exitcode == 0, f"worker failed: {status} {payload}"
    assert status == "ok", payload

    after_ws = creation_generation(workspace)
    assert after_ws[1] is not None and after_ws[1] != before_ws[1]
    if root_id:
        after_root = creation_generation(workspace, root_id=root_id)
        assert before_root is not None
        assert after_root[1] is not None and after_root[1] != before_root[1]


def test_retirement_and_recreation_invalidate_older_prepared_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "utime", _fail_nofollow_utime)
    workspace = tmp_path / "runs"
    workspace.mkdir(parents=True, exist_ok=True)

    with pinned_creation_generation(workspace, root_id="retire-root") as before_prepare:
        with subagent_root_creation_guard(workspace, "retire-root"):
            note_creation_commit(workspace)
        assert creation_root_sidecars_exist(workspace, "retire-root")
        assert retire_subagent_creation_root(
            workspace, "retire-root", verified_inactive=lambda: nullcontext(True),
        )
        assert not creation_root_sidecars_exist(workspace, "retire-root")
        after_retire = creation_generation(workspace, root_id="retire-root")
        assert after_retire[1] is None
        assert after_retire[2] != before_prepare[2]

        # 退役后重建同名根，旧准备快照仍然失效
        with subagent_root_creation_guard(workspace, "retire-root"):
            note_creation_commit(workspace)
        after_recreate = creation_generation(workspace, root_id="retire-root")
        assert after_recreate != before_prepare
        assert after_recreate[1] is not None


def test_simulated_io_error_preserves_original_exception_causality_and_releases_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "runs"
    workspace.mkdir(parents=True, exist_ok=True)
    guard_key = str(_guard_path(workspace))
    original_writer = coordination.write_private_json_file_atomic_unlocked

    def fail_on_marker(path: Path, payload: object, **kwargs) -> None:
        if path == _guard_path(workspace):
            raise OSError(errno.EIO, "simulated marker I/O error")
        original_writer(path, payload, **kwargs)

    monkeypatch.setattr(coordination, "write_private_json_file_atomic_unlocked", fail_on_marker)
    fd_before = _open_fd_count()

    with pytest.raises(OSError) as exc_info:
        with subagent_creation_guard(workspace):
            note_creation_commit(workspace)

    assert exc_info.value.errno == errno.EIO
    assert exc_info.value.__cause__ is None

    # 锁与代次钉住引用均已完整归还，且 FD 无泄漏
    with _CREATION_GENERATIONS_LOCK:
        entry = _CREATION_GENERATIONS.get(guard_key)
        assert entry is not None and entry[1] == 0
    monkeypatch.setattr(coordination, "write_private_json_file_atomic_unlocked", original_writer)
    with subagent_creation_guard(workspace, blocking=False):
        pass
    assert _open_fd_count() - fd_before == 0
