"""只读 SQLite 投影连接复用时的目录预约计数、目录打开计数与快照换代语义回归测试。"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")


def _owner_root(tmp_path: Path, owner_kind: str) -> Path:
    base = tmp_path / "d1" / "d2" / "d3" / "home"
    if owner_kind == "local":
        root = base / "owners" / "local" / "main"
    else:
        root = base / "owners" / "providers" / "feishu" / "users" / "ou_synth_ro_reuse"
    root.mkdir(parents=True, exist_ok=True)
    current = tmp_path
    for part in root.relative_to(tmp_path).parts:
        current = current / part
        current.chmod(0o700)
    return root


def _build_projection_db(db_path: Path, *, generation_tag: str, count: int = 64) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db_path.parent.chmod(0o700)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS records(idx INTEGER PRIMARY KEY, tag TEXT NOT NULL)")
        conn.execute("DELETE FROM records")
        conn.executemany(
            "INSERT INTO records(idx, tag) VALUES (?, ?)",
            [(idx, f"{generation_tag}-{idx}") for idx in range(count)],
        )
        conn.commit()
    db_path.chmod(0o600)
    with runtime_db_generation_guard(db_path):
        pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory reservation and dir_fd walk")
@pytest.mark.parametrize(
    ("owner_kind", "stable_wal_snapshot"),
    [
        ("local", False),
        ("local", True),
        ("feishu", False),
        ("feishu", True),
    ],
)
def test_reused_projection_100_reads_do_not_reserve_or_reopen_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_kind: str,
    stable_wal_snapshot: bool,
) -> None:
    owner_dir = _owner_root(tmp_path, owner_kind)
    db_path = owner_dir / "projections" / "ready" / "state.sqlite3"
    _build_projection_db(db_path, generation_tag="gen1")
    depth = len(db_path.parent.parts)
    assert depth >= 10

    # Keep WAL/SHM live during stable_wal_snapshot reads, matching active gateway projections.
    writer = sqlite3.connect(db_path)
    writer.execute("SELECT COUNT(*) FROM records").fetchone()
    try:
        orig_reserve = sqlite_pool.reserve_readonly_sqlite_connection
        orig_open = os.open
        counts = {"reserve": 0, "dir_open": 0, "open": 0}

        def spy_reserve(*args, **kwargs):
            counts["reserve"] += 1
            return orig_reserve(*args, **kwargs)

        def spy_open(path, flags, mode=0o777, *, dir_fd=None):
            counts["open"] += 1
            if flags & os.O_DIRECTORY:
                counts["dir_open"] += 1
            if dir_fd is None:
                return orig_open(path, flags, mode)
            return orig_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(sqlite_pool, "reserve_readonly_sqlite_connection", spy_reserve)
        monkeypatch.setattr(os, "open", spy_open)
        monkeypatch.setattr(os, "supports_dir_fd", set(os.supports_dir_fd) | {spy_open})

        per_read_after_first: list[tuple[int, int, int]] = []
        with sqlite_connection_scope(True):
            for read_idx in range(100):
                before = (counts["reserve"], counts["dir_open"], counts["open"])
                with readonly_sqlite_connection(
                    db_path,
                    blocking=False,
                    deadline=time.monotonic() + 5.0,
                    stable_wal_snapshot=stable_wal_snapshot,
                ) as ro:
                    row = ro.execute(
                        "SELECT tag FROM records WHERE idx = ?",
                        (read_idx % 64,),
                    ).fetchone()
                    assert row == (f"gen1-{read_idx % 64}",)
                after = (counts["reserve"], counts["dir_open"], counts["open"])
                delta = (after[0] - before[0], after[1] - before[1], after[2] - before[2])
                if read_idx == 0:
                    assert delta[0] >= 1 and delta[1] == depth
                else:
                    per_read_after_first.append(delta)

        assert len(per_read_after_first) == 99
        warm_reserves = sum(item[0] for item in per_read_after_first)
        warm_dir_opens = sum(item[1] for item in per_read_after_first)
        warm_opens = sum(item[2] for item in per_read_after_first)
        assert warm_reserves == 0, f"expected 0 reservations across 99 reused reads, got {warm_reserves}"
        assert warm_dir_opens == 0, f"expected 0 directory opens across 99 reused reads, got {warm_dir_opens}"
        assert warm_opens == 0, f"expected 0 os.open calls across 99 reused reads, got {warm_opens}"
    finally:
        writer.close()


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
@pytest.mark.parametrize("replace_generation_lock", [False, True])
def test_atomic_replacement_to_new_generation_reads_new_content(
    tmp_path: Path,
    owner_kind: str,
    replace_generation_lock: bool,
) -> None:
    owner_dir = _owner_root(tmp_path, owner_kind)
    db_path = owner_dir / "projections" / "state.sqlite3"
    _build_projection_db(db_path, generation_tag="gen1")

    staging_dir = owner_dir / "staging"
    staged_db = staging_dir / "state.sqlite3"
    _build_projection_db(staged_db, generation_tag="gen2")

    with sqlite_connection_scope(True):
        for _ in range(3):
            with readonly_sqlite_connection(db_path, blocking=False) as ro:
                assert ro.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
                assert ro.execute("SELECT COUNT(*) FROM records").fetchone() == (64,)

        for suffix in ("-wal", "-shm", "-journal"):
            db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
            staged_db.with_name(staged_db.name + suffix).unlink(missing_ok=True)
        os.replace(staged_db, db_path)
        if replace_generation_lock:
            os.replace(
                staged_db.with_name(staged_db.name + ".generation.lock"),
                db_path.with_name(db_path.name + ".generation.lock"),
            )

        with readonly_sqlite_connection(db_path, blocking=False) as ro:
            assert ro.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen2-0",)
            assert ro.execute("SELECT tag FROM records WHERE idx = 63").fetchone() == ("gen2-63",)


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_deleted_database_raises_identical_error_after_reuse(
    tmp_path: Path,
    owner_kind: str,
) -> None:
    owner_dir = _owner_root(tmp_path, owner_kind)
    baseline_missing = owner_dir / "projections" / "never_created.sqlite3"
    baseline_missing.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    baseline_missing.parent.chmod(0o700)

    with pytest.raises(ProjectionReadUnavailableError) as baseline_exc:
        with readonly_sqlite_connection(baseline_missing, blocking=False):
            pytest.fail("missing database should not open")

    db_path = owner_dir / "projections" / "never_created.sqlite3"
    _build_projection_db(db_path, generation_tag="gen1")

    with sqlite_connection_scope(True):
        for _ in range(3):
            with readonly_sqlite_connection(db_path, blocking=False) as ro:
                assert ro.execute("SELECT tag FROM records WHERE idx = 5").fetchone() == ("gen1-5",)

        for suffix in ("", "-wal", "-shm", "-journal"):
            db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)

        with pytest.raises(ProjectionReadUnavailableError) as deleted_exc:
            with readonly_sqlite_connection(db_path, blocking=False):
                pytest.fail("deleted database should not reuse stale connection")

    expected = baseline_exc.value
    actual = deleted_exc.value
    assert (
        actual.reason,
        actual.retryable,
        actual.effect_outcome,
        actual.operation,
        actual.database,
        str(actual),
    ) == (
        expected.reason,
        expected.retryable,
        expected.effect_outcome,
        expected.operation,
        expected.database,
        str(expected),
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and symlink swap")
def test_reused_connection_preserves_per_read_snapshot_and_permission_checks(tmp_path: Path) -> None:
    owner_dir = _owner_root(tmp_path, "feishu")
    db_path = owner_dir / "projections" / "snapshot.sqlite3"
    _build_projection_db(db_path, generation_tag="v1")

    with closing(sqlite3.connect(db_path)) as writer, sqlite_connection_scope(True):
        with readonly_sqlite_connection(db_path, blocking=False, stable_wal_snapshot=True) as ro1:
            assert ro1.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("v1-0",)

        writer.execute("UPDATE records SET tag = 'v2-0' WHERE idx = 0")
        writer.commit()

        with readonly_sqlite_connection(db_path, blocking=False, stable_wal_snapshot=True) as ro2:
            ro2.execute("BEGIN")
            assert ro2.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("v2-0",)
            writer.execute("UPDATE records SET tag = 'v3-0' WHERE idx = 0")
            writer.commit()
            # Same logical read holding BEGIN keeps its snapshot isolated from concurrent writer commits.
            assert ro2.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("v2-0",)

        # Next logical read on the reused connection gets a fresh snapshot seeing v3-0.
        with readonly_sqlite_connection(db_path, blocking=False, stable_wal_snapshot=True) as ro3:
            assert ro3.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("v3-0",)

        db_path.parent.chmod(0o755)
        try:
            with pytest.raises(ProjectionReadUnavailableError) as perm_exc:
                with readonly_sqlite_connection(db_path, blocking=False, require_private_directory=True):
                    pytest.fail("widened parent directory should be rejected")
            assert perm_exc.value.reason == "projection_permission_repair_required"
        finally:
            db_path.parent.chmod(0o700)

        with readonly_sqlite_connection(db_path, blocking=False, stable_wal_snapshot=True) as ro4:
            assert ro4.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("v3-0",)


def _assert_same_projection_error(
    actual: ProjectionReadUnavailableError,
    expected: ProjectionReadUnavailableError,
) -> None:
    assert (
        actual.reason,
        actual.retryable,
        actual.effect_outcome,
        actual.operation,
        actual.database,
        str(actual),
    ) == (
        expected.reason,
        expected.retryable,
        expected.effect_outcome,
        expected.operation,
        expected.database,
        str(expected),
    )


def _swap_parent_into_new_ancestor_chain(root_base: Path, parent_dir: Path, *, fault: str) -> Path:
    orig_parent_ino = parent_dir.lstat().st_ino
    orig_d2_ino = (root_base / "d1" / "d2").lstat().st_ino
    rel_parent_parent = parent_dir.parent.relative_to(root_base)

    parked_parent = root_base / "parked_projection_parent"
    retired_d1 = root_base / f"d1_retired_{fault}"
    parent_dir.rename(parked_parent)
    (root_base / "d1").rename(retired_d1)

    if fault == "symlink_ancestor":
        target_d2 = root_base / "symlink_target_d2"
        tail_parts = rel_parent_parent.parts[2:]
        cur = target_d2
        cur.mkdir(parents=True, exist_ok=True)
        cur.chmod(0o700)
        for part in tail_parts:
            cur = cur / part
            cur.mkdir(exist_ok=True)
            cur.chmod(0o700)
        new_d1 = root_base / "d1"
        new_d1.mkdir(mode=0o700)
        new_d1.chmod(0o700)
        (new_d1 / "d2").symlink_to(target_d2)
        parked_parent.rename(cur / parent_dir.name)
        assert parent_dir.lstat().st_ino == orig_parent_ino
        return target_d2

    cur = root_base
    for part in rel_parent_parent.parts:
        cur = cur / part
        cur.mkdir(exist_ok=True)
        cur.chmod(0o700)
    parked_parent.rename(parent_dir)
    new_d2 = root_base / "d1" / "d2"
    assert new_d2.lstat().st_ino != orig_d2_ino
    assert parent_dir.lstat().st_ino == orig_parent_ino
    if fault == "untrusted_mode":
        new_d2.chmod(0o777)
    return new_d2


@pytest.mark.skipif(os.name == "nt", reason="POSIX ancestor trust gate permissions")
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_ancestor_chmod_rejected_on_next_physical_open(
    tmp_path: Path,
    owner_kind: str,
) -> None:
    cold_base = tmp_path / "cold"
    cold_base.mkdir(mode=0o700)
    cold_owner = _owner_root(cold_base, owner_kind)
    cold_db = cold_owner / "projections" / "state.sqlite3"
    _build_projection_db(cold_db, generation_tag="gen1")
    cold_ancestor = cold_base / "d1" / "d2"
    cold_ancestor.chmod(0o777)
    try:
        with pytest.raises(ProjectionReadUnavailableError) as baseline_exc:
            with readonly_sqlite_connection(cold_db, blocking=False):
                pytest.fail("cold read must reject untrusted ancestor")
    finally:
        cold_ancestor.chmod(0o700)

    warm_base = tmp_path / "warm"
    warm_base.mkdir(mode=0o700)
    warm_owner = _owner_root(warm_base, owner_kind)
    db_path = warm_owner / "projections" / "state.sqlite3"
    _build_projection_db(db_path, generation_tag="gen1")
    warm_ancestor = warm_base / "d1" / "d2"

    with sqlite_connection_scope(True):
        for _ in range(2):
            with readonly_sqlite_connection(db_path, blocking=False) as ro:
                assert ro.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
                assert ro.execute("SELECT tag FROM records WHERE idx = 63").fetchone() == ("gen1-63",)

        warm_ancestor.chmod(0o777)
        try:
            # 祖先权限在物理打开时核验。已持有的库读完本次租期后，强制新开必须拒绝。
            with readonly_sqlite_connection(db_path, blocking=False) as held:
                assert held._target is ro._target
                assert held.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
            with sqlite_connection_scope(False), pytest.raises(ProjectionReadUnavailableError) as warm_exc:
                with readonly_sqlite_connection(db_path, blocking=False):
                    pytest.fail("new open must reject ancestor chmod")
            assert warm_exc.value.reason == "projection_path_access_denied"
            _assert_same_projection_error(warm_exc.value, baseline_exc.value)
        finally:
            warm_ancestor.chmod(0o700)

        with readonly_sqlite_connection(db_path, blocking=False) as ro_recovered:
            assert ro_recovered.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)

        try:
            with readonly_sqlite_connection(db_path, blocking=False) as ro_mid:
                assert ro_mid.execute("SELECT tag FROM records WHERE idx = 1").fetchone() == ("gen1-1",)
                warm_ancestor.chmod(0o777)
            with sqlite_connection_scope(False), pytest.raises(ProjectionReadUnavailableError) as mid_exc:
                with readonly_sqlite_connection(db_path, blocking=False):
                    pytest.fail("new open must reject chmod during prior read")
            _assert_same_projection_error(mid_exc.value, baseline_exc.value)
        finally:
            warm_ancestor.chmod(0o700)


@pytest.mark.skipif(os.name == "nt", reason="POSIX ancestor chain identity and symlink checks")
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
@pytest.mark.parametrize("fault", ["untrusted_mode", "symlink_ancestor", "mid_read_private_chain"])
def test_same_database_after_ancestor_replacement_and_reopen(
    tmp_path: Path,
    owner_kind: str,
    fault: str,
) -> None:
    cold_base = tmp_path / "cold"
    cold_base.mkdir(mode=0o700)
    cold_owner = _owner_root(cold_base, owner_kind)
    cold_db = cold_owner / "projections" / "state.sqlite3"
    _build_projection_db(cold_db, generation_tag="gen1")

    warm_base = tmp_path / "warm"
    warm_base.mkdir(mode=0o700)
    warm_owner = _owner_root(warm_base, owner_kind)
    db_path = warm_owner / "projections" / "state.sqlite3"
    _build_projection_db(db_path, generation_tag="gen1")

    cold_mutated: Path | None = None
    warm_mutated: Path | None = None
    try:
        if fault == "mid_read_private_chain":
            # 原目录移出又放回同一路径，主库未换代。读中、复用和再次打开均可读。
            for base, path in ((cold_base, cold_db), (warm_base, db_path)):
                with sqlite_connection_scope(True):
                    if path == db_path:
                        with readonly_sqlite_connection(path, blocking=False) as first:
                            assert first.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
                    with readonly_sqlite_connection(path, blocking=False) as active:
                        if path == db_path:
                            assert active._target is first._target
                        _swap_parent_into_new_ancestor_chain(base, path.parent, fault=fault)
                        assert active.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
                with readonly_sqlite_connection(path, blocking=False) as reopened:
                    assert reopened.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
        else:
            cold_mutated = _swap_parent_into_new_ancestor_chain(cold_base, cold_db.parent, fault=fault)
            with pytest.raises(ProjectionReadUnavailableError) as baseline_exc:
                with readonly_sqlite_connection(cold_db, blocking=False):
                    pytest.fail("cold read must reject swapped untrusted/symlink ancestor chain")

            with sqlite_connection_scope(True):
                for _ in range(2):
                    with readonly_sqlite_connection(db_path, blocking=False) as ro:
                        assert ro.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
                warm_mutated = _swap_parent_into_new_ancestor_chain(warm_base, db_path.parent, fault=fault)
                if fault == "untrusted_mode":
                    with readonly_sqlite_connection(db_path, blocking=False) as held:
                        assert held._target is ro._target
                        assert held.execute("SELECT tag FROM records WHERE idx = 0").fetchone() == ("gen1-0",)
                # 链接替换仍在复用时拒绝，原路径换上层后权限留到下次物理打开核验。
                with pytest.raises(ProjectionReadUnavailableError) as warm_exc:
                    if fault == "symlink_ancestor":
                        with readonly_sqlite_connection(db_path, blocking=False):
                            pytest.fail("reused read must reject symlink ancestor")
                    else:
                        with sqlite_connection_scope(False), readonly_sqlite_connection(db_path, blocking=False):
                            pytest.fail("new open must reject untrusted ancestor")
            _assert_same_projection_error(warm_exc.value, baseline_exc.value)
    finally:
        for item in (cold_mutated, warm_mutated):
            if item is not None and not item.is_symlink() and item.exists():
                item.chmod(0o700)
