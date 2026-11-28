"""技能提案投影在并发读、SQLite 空闲退役和 fork 后保留原始提案。"""

import json
import multiprocessing
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.skill_proposal_index import ProposalIndexUnavailable, index_for
from agent_py_agent.agent.conversation.input_resource_retry import (
    INPUT_RESOURCE_RETRY_BUDGET_SECONDS,
)
from agent_py_agent.agent.io import sqlite_pool


def _directory(root, label):
    directory = root / label
    directory.mkdir()
    (directory / "record.json").write_text(
        json.dumps({"proposal_id": label, "status": "pending", "created_at": "2026-11-28"}),
        encoding="utf-8",
    )
    return directory


def _read(path):
    return SimpleNamespace(**json.loads(path.read_text(encoding="utf-8")))


def _page(directory, *, index=None, read=_read):
    rows, _ = (index if index is not None else index_for(directory)).page(
        directory,
        read=read,
        scan_limit=256,
        limit=1,
        status="pending",
        before=None,
        inclusive=False,
    )
    return rows


def _expected(directory):
    return ((directory.name, "pending", "2026-11-28"),)


def _reserved(directory):
    rows = sqlite_pool.sqlite_health_snapshot()["by_db"]
    return sum(
        row["reserved"] for path, row in rows.items() if Path(path).is_relative_to(directory)
    )


def _retire():
    return sqlite_pool.retire_idle_connections(
        now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1
    )


def test_shared_retirement_releases_80_idle_owner_connections_and_skips_live_reader(tmp_path):
    directories = [_directory(tmp_path, f"owner-{n}") for n in range(80)]
    # 有活跃宿主引用时，物理归还也不能依赖弱引用析构。
    indexes = [index_for(directory) for directory in directories]
    for directory, index in zip(directories, indexes, strict=True):
        assert _page(directory, index=index) == _expected(directory)
    assert 0 < _reserved(tmp_path) <= 80

    active = _directory(tmp_path, "active")
    reading, resume = Event(), Event()

    def held_read(path):
        reading.set()
        assert resume.wait(15)
        return _read(path)

    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(_page, active, read=held_read)
        try:
            assert reading.wait(10)
            _retire()
            assert _reserved(active) == 1
            assert _reserved(tmp_path) == 1
        finally:
            resume.set()
        assert pending.result(timeout=10) == _expected(active)
    _retire()
    assert _reserved(tmp_path) == 0
    assert _page(directories[0], index=indexes[0]) == _expected(directories[0])
    _retire()


@pytest.mark.parametrize(
    "replace_directory", [False, True], ids=["retired-connection", "replaced-inode"]
)
def test_first_page_after_replacement_rebuilds_from_native_source(tmp_path, replace_directory):
    directory = _directory(tmp_path, "old")
    index = index_for(directory)
    assert _page(directory, index=index) == _expected(directory)
    with index.pool.checkout() as old_connection:
        assert old_connection.execute("SELECT 1").fetchone() == (1,)
    assert _reserved(directory) == 1
    assert not sqlite_pool.physical_sqlite_close_confirmed(old_connection)

    before = directory.stat()
    if replace_directory:
        directory.rename(tmp_path / "old-inode")
        directory.mkdir()
        assert not os.path.samestat(before, directory.stat())
    else:
        _retire()
        assert _reserved(directory) == 0
        assert sqlite_pool.physical_sqlite_close_confirmed(old_connection)
    source = directory / "record.json"
    source.write_text(
        json.dumps({"proposal_id": "replacement", "status": "pending", "created_at": "new"}),
        encoding="utf-8",
    )
    if not replace_directory:
        # 覆写同一原档不会改变父目录的 mtime，旧索引不能凭目录签名冒充新物理库已完成。
        assert directory.stat().st_mtime_ns == before.st_mtime_ns
    reads = []

    def read(path):
        reads.append(path)
        return _read(path)

    assert _page(directory, index=index, read=read) == (("replacement", "pending", "new"),)
    assert reads == [source]
    assert _reserved(directory) == 1
    assert sqlite_pool.physical_sqlite_close_confirmed(old_connection)
    with index.pool.checkout() as replacement:
        assert replacement is not old_connection
        assert replacement.execute("SELECT 1").fetchone() == (1,)
    _retire()
    assert sqlite_pool.physical_sqlite_close_confirmed(replacement)
    assert _reserved(directory) == 0


def test_process_pressure_reclaims_idle_owner_tickets_for_80_unrelated_connections(tmp_path):
    owners = tmp_path / "owners"
    owners.mkdir()
    directories = [_directory(owners, f"p-{n}") for n in range(80)]
    indexes = [index_for(directory) for directory in directories]
    for directory, index in zip(directories, indexes, strict=True):
        assert _page(directory, index=index) == _expected(directory)
    limit = sqlite_pool.sqlite_capacity_limits()["per_process"]
    with ExitStack() as stack:
        active = [
            stack.enter_context(
                closing(
                    sqlite_pool.open_budgeted_sqlite(
                        tmp_path / f"active-{n}.db", ":memory:", timeout=0
                    )
                )
            )
            for n in range(80)
        ]
        assert _reserved(owners) <= limit - len(active)
        assert all(db.execute("SELECT 1").fetchone() == (1,) for db in active)
    _retire()
    assert _reserved(tmp_path) == 0


def test_32_warm_readers_get_the_same_rows_without_rebuilding(tmp_path):
    directory = _directory(tmp_path, "hot")
    assert _page(directory) == _expected(directory)
    start = Barrier(32)

    def read_concurrently():
        start.wait(10)
        return _page(directory, read=lambda _path: pytest.fail("热页重复读取原档"))

    with ThreadPoolExecutor(max_workers=32) as workers:
        futures = [workers.submit(read_concurrently) for _ in range(32)]
        assert [future.result(timeout=10) for future in futures] == [_expected(directory)] * 32
    _retire()


def test_cold_builder_does_not_park_31_other_requests_and_all_can_retry(tmp_path):
    directory = _directory(tmp_path, "cold")
    started, release, gate = Event(), Event(), Barrier(32)
    reads = []

    def read_once(path):
        reads.append(path.name)
        started.set()
        assert release.wait(15)
        return _read(path)

    def follower():
        gate.wait(10)
        with pytest.raises(ProposalIndexUnavailable) as error:
            _page(directory, read=read_once)
        return error.value.code

    with ThreadPoolExecutor(max_workers=32) as workers:
        leader = workers.submit(_page, directory, read=read_once)
        try:
            assert started.wait(10)
            calls = [workers.submit(follower) for _ in range(31)]
            gate.wait(10)
            _, pending = wait(calls, timeout=INPUT_RESOURCE_RETRY_BUDGET_SECONDS / 2)
            assert not pending, "冷建仍被 Event 持有时其他请求须能先行退出"
            assert [f.result() for f in calls] == ["SKILL_PROPOSAL_INDEX_BUSY"] * 31
        finally:
            release.set()
        assert leader.result(timeout=10) == _expected(directory)
        retries = [workers.submit(_page, directory, read=read_once) for _ in calls]
        assert [f.result(timeout=10) for f in retries] == [_expected(directory)] * 31
    assert reads == ["record.json"]
    _retire()


def _fork_child(directory, inherited):
    assert _page(directory, index=inherited) == _expected(directory)
    assert _reserved(directory) == 1
    assert index_for(directory) is not inherited
    assert _page(directory) == _expected(directory)
    _retire()
    assert _reserved(directory) == 0


def _fork_while_parent_is_building(root):
    directory = _directory(root, "fork")
    inherited = index_for(directory)
    reading, resume = Event(), Event()

    def held_read(path):
        reading.set()
        assert resume.wait(20)
        return _read(path)

    with ThreadPoolExecutor(max_workers=1) as worker:
        parent = worker.submit(_page, directory, index=inherited, read=held_read)
        try:
            assert reading.wait(10)
            child = multiprocessing.get_context("fork").Process(
                target=_fork_child, args=(directory, inherited)
            )
            child.start()
            try:
                child.join(10)
                assert child.exitcode == 0, "子进程不能沿用父代在手锁或连接"
            finally:
                if child.is_alive():
                    child.kill()
                    child.join()
                child.close()
            assert _reserved(directory) == 1
        finally:
            resume.set()
        assert parent.result(timeout=10) == _expected(directory)
    assert _page(directory, index=inherited) == _expected(directory)
    _retire()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork")
def test_fork_rebinds_inherited_projection_without_waiting_for_parent(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from agent_py_agent.tests.test_r3_skill_proposal_index_lifecycle "
            "import _fork_while_parent_is_building as run; run(Path(sys.argv[1]))",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
