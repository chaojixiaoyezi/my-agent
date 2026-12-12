"""T3-2: dir_fd relative fstatat keeps all path-safety refusals and Windows fallback."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.conversation import background_process_view as bg
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


@pytest.fixture(autouse=True)
def _clear_bg_cache():
    bg._clear_background_process_view_cache()
    yield
    bg._clear_background_process_view_cache()


def _write_record(
    root: Path,
    session_id: str,
    *,
    owner_home: Path,
    owner_id: str,
    thread_id: str = "thr-t3-2",
    command: str = "echo ok",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{session_id}.json"
    payload = {
        "session_id": session_id,
        "status": "exited",
        "pid": 999999,
        "command": command,
        "cwd": str(owner_home),
        "started_at": 1700000000.0,
        "finished_at": 1700000001.0,
        "exit_code": 0,
        "access_scope": {
            "owner_home": str(owner_home),
            "owner_id": owner_id,
            "thread_id": thread_id,
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    old = time.time() - 120
    os.utime(path, (old, old))
    return path


def _setup_warm_owner(tmp_path: Path, identity: OwnerIdentity) -> tuple[object, Path, Path]:
    owner = resolve_owner_home(tmp_path, identity)
    finished = process_session_store_root(owner.home_dir, owner.home_dir) / "finished"
    rec = _write_record(finished, "bg-target", owner_home=owner.home_dir, owner_id=owner.owner_id)
    warm = bg.list_background_processes(
        owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id,
    )
    assert warm["projection_ok"]
    assert [item["session_id"] for item in warm["items"]] == ["bg-target"]
    return owner, finished, rec


@pytest.mark.parametrize(
    "identity",
    [OwnerIdentity.provider_user("feishu", "t3-2-user"), OwnerIdentity.local_main()],
)
def test_refuses_symlink_hardlink_directory_fifo_after_warm_cache(tmp_path, identity):
    # 1) Record replaced by a symlink.
    owner, finished, rec = _setup_warm_owner(tmp_path / "sym", identity)
    outside = tmp_path / "sym" / "outside.json"
    outside.write_text(rec.read_text(encoding="utf-8"), encoding="utf-8")
    rec.unlink()
    rec.symlink_to(outside)
    res_sym = bg.list_background_processes(owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id)
    assert not res_sym["projection_ok"]
    assert any(err["error"] == "NoFollowPathError" for err in res_sym["errors"])

    # 2) Record given a second hard link (st_nlink == 2).
    bg._clear_background_process_view_cache()
    owner, finished, rec = _setup_warm_owner(tmp_path / "hl", identity)
    os.link(rec, finished / "extra-hardlink")
    assert rec.lstat().st_nlink == 2
    res_hl = bg.list_background_processes(owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id)
    assert not res_hl["projection_ok"]
    assert any(err["error"] == "NoFollowPathError" for err in res_hl["errors"])

    # 3) Record replaced by a directory.
    bg._clear_background_process_view_cache()
    owner, finished, rec = _setup_warm_owner(tmp_path / "dir", identity)
    rec.unlink()
    rec.mkdir()
    res_dir = bg.list_background_processes(owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id)
    assert not res_dir["projection_ok"]
    assert any(err["error"] == "NoFollowPathError" for err in res_dir["errors"])

    # 4) Record replaced by a FIFO.
    bg._clear_background_process_view_cache()
    owner, finished, rec = _setup_warm_owner(tmp_path / "fifo", identity)
    rec.unlink()
    os.mkfifo(rec)
    res_fifo = bg.list_background_processes(owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id)
    assert not res_fifo["projection_ok"]
    assert any(err["error"] == "NoFollowPathError" for err in res_fifo["errors"])


def test_refuses_directory_renamed_and_replaced_between_and_during_scan(tmp_path, monkeypatch):
    owner, finished, rec = _setup_warm_owner(tmp_path / "rename", OwnerIdentity.provider_user("feishu", "t3-2-ren"))
    # Case A: renamed between rounds and replaced with a new directory holding a symlink.
    moved = finished.parent / "finished-old"
    finished.rename(moved)
    finished.mkdir()
    (finished / "bg-target.json").symlink_to(moved / "bg-target.json")
    res_between = bg.list_background_processes(
        owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id,
    )
    assert not res_between["projection_ok"]
    assert any(err["error"] == "NoFollowPathError" for err in res_between["errors"])

    # Case B: renamed and replaced with a brand-new directory mid-scan (every attempt).
    bg._clear_background_process_view_cache()
    owner2, finished2, _ = _setup_warm_owner(tmp_path / "mid", OwnerIdentity.local_main())
    orig_dir_key = bg._directory_stat_key
    calls = {"n": 0}

    def swap_on_after(root: Path):
        if root == finished2:
            calls["n"] += 1
            if calls["n"] % 2 == 0:
                backup = finished2.parent / f"finished-swapped-{calls['n']}"
                finished2.rename(backup)
                finished2.mkdir()
                _write_record(
                    finished2, "bg-target", owner_home=owner2.home_dir, owner_id=owner2.owner_id,
                )
        return orig_dir_key(root)

    monkeypatch.setattr(bg, "_directory_stat_key", swap_on_after)
    res_mid = bg.list_background_processes(
        owner2.home_dir, thread_id="thr-t3-2", expected_owner_id=owner2.owner_id,
    )
    assert not res_mid["projection_ok"]
    assert any(err.get("error_code") == "DIRECTORY_CHANGED_DURING_READ" for err in res_mid["errors"])


def test_windows_no_dir_fd_fallback_keeps_old_path_behaviour(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "supports_dir_fd", set())
    monkeypatch.setattr(nofollow_fs, "_DIR_FD_SUPPORTED", False)

    owner, finished, rec = _setup_warm_owner(tmp_path / "win", OwnerIdentity.provider_user("feishu", "t3-2-win"))
    dirfd_calls = 0
    lstat_calls = 0
    orig_stat = os.stat
    orig_lstat = os.lstat

    def spy_stat(path, *args, **kwargs):
        nonlocal dirfd_calls
        if kwargs.get("dir_fd") is not None:
            dirfd_calls += 1
        return orig_stat(path, *args, **kwargs)

    def spy_lstat(path, *args, **kwargs):
        nonlocal lstat_calls
        lstat_calls += 1
        return orig_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "lstat", spy_lstat)

    warm_hit = bg.list_background_processes(
        owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id,
    )
    assert warm_hit["projection_ok"]
    assert [item["session_id"] for item in warm_hit["items"]] == ["bg-target"]
    assert dirfd_calls == 0
    assert lstat_calls > 0

    # Refusal still works without dir_fd: hardlink st_nlink == 2.
    os.link(rec, finished / "win-hardlink")
    refused = bg.list_background_processes(
        owner.home_dir, thread_id="thr-t3-2", expected_owner_id=owner.owner_id,
    )
    assert not refused["projection_ok"]
    assert any(err["error"] == "NoFollowPathError" for err in refused["errors"])


def test_regression_n0_and_n1000_uses_single_dirfd_fstatat_not_double_lstat(tmp_path):
    owner = resolve_owner_home(tmp_path, OwnerIdentity.local_main())
    home = owner.home_dir
    finished = process_session_store_root(home, home) / "finished"
    finished.mkdir(parents=True, exist_ok=True)

    def measure(n_files: int) -> tuple[int, int]:
        bg._clear_background_process_view_cache()
        for p in list(finished.glob("bg-*.json")):
            p.unlink()
        for i in range(n_files):
            _write_record(
                finished, f"bg-perf-{i:04d}",
                owner_home=home, owner_id=owner.owner_id, thread_id="thr-other",
            )
        # Warm cache.
        warm = bg.list_background_processes(
            home, thread_id="thr-t3-2", active_only=False, expected_owner_id=owner.owner_id,
        )
        assert warm["projection_ok"]

        lstat_count = 0
        dirfd_count = 0
        orig_lstat = os.lstat
        orig_stat = os.stat

        def spy_lstat(path, *args, **kwargs):
            nonlocal lstat_count
            lstat_count += 1
            return orig_lstat(path, *args, **kwargs)

        def spy_stat(path, *args, **kwargs):
            nonlocal dirfd_count
            if kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False:
                dirfd_count += 1
            return orig_stat(path, *args, **kwargs)

        os.lstat = spy_lstat
        os.stat = spy_stat
        try:
            again = bg.list_background_processes(
                home, thread_id="thr-t3-2", active_only=False, expected_owner_id=owner.owner_id,
            )
            assert again["projection_ok"]
        finally:
            os.lstat = orig_lstat
            os.stat = orig_stat
        return lstat_count, dirfd_count

    lstat_0, dirfd_0 = measure(0)
    lstat_1000, dirfd_1000 = measure(1000)
    assert dirfd_0 == 0
    # On 298dce7be, N=1000 does 2000+ lstats and 0 dir_fd fstatat calls.
    # With T3-2, N=1000 does 1000 dir_fd fstatat calls and ~same lstats as N=0.
    assert dirfd_1000 == 1000, f"expected 1000 dir_fd fstatat calls, got {dirfd_1000}"
    assert lstat_1000 <= lstat_0 + 25, f"expected low lstat at N=1000, got lstat_0={lstat_0}, lstat_1000={lstat_1000}"
