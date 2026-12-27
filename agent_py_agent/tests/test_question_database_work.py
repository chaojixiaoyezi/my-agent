"""在两档历史上按真实读写入口数调用，下一步重新判断库和观测。"""
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import context_calibration_carry as carry
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_history"])
def owner(tmp_path, request):
    home = tmp_path / "owners" / request.param
    home.mkdir(parents=True, mode=0o700)
    try:
        with kept_files.writable_process_scope():
            yield home
    finally:
        kept_files.close_connections(home)


@pytest.fixture(params=[4500, 45000])
def history(request):
    def fill(db, insert):
        db.execute("WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<?) "
                   + insert + " FROM n", (request.param,))
    return fill


def test_ratio_writes_only_on_effective_change_or_refresh(owner, history, monkeypatch):
    path = owner / "data/context/calibration.json"
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_context_calibration_json=path))
    assert carry.record_owner_ratio(agent, "scope", 10000, 2000)
    with kept_files.transaction(owner, scope="user") as db:
        history(db, "INSERT INTO kept_files(family,key,body,revision,mtime_ns) SELECT 'other',i,x'01',1,i")
    writes = []
    save = kept_files.write

    def count(name, data, **kwargs):
        writes.append(name)
        return save(name, data, **kwargs)

    monkeypatch.setattr(kept_files, "write", count)
    for raw, used in ((12001, 3000), (14000, 6500), (20000, 10000)):
        assert carry.record_owner_ratio(agent, "scope", raw, used)
    assert writes == []
    assert carry.record_owner_ratio(agent, "scope", 12000, 9000)
    current = carry.read_owner_ratio(agent, "scope")
    assert current["provider_input_tokens"] == 9000 and writes == [path]
    monkeypatch.setattr(carry, "time", SimpleNamespace(time=lambda: current["observed_at"] + carry._REFRESH_SECONDS))
    assert carry.record_owner_ratio(agent, "scope", 12000, 9000)
    assert writes == [path, path]


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 53, 1), reason="本版 SQLite 没有可靠的 NOOP 帧数")
def test_small_full_commits_leave_wal_probing_to_the_boundary(tmp_path, history, monkeypatch):
    path = kept_files.db_path_for_root(tmp_path)
    probes = []
    original = kept_files._gateway_log_end

    def inspect(conn, fd, size):
        probes.append(size)
        return original(conn, fd, size)

    try:
        with kept_files.transaction(tmp_path) as db:
            db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, v INTEGER)")
            history(db, "INSERT INTO history SELECT i,0")
        with closing(sqlite3.connect(path, isolation_level=None)) as other:
            assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
            monkeypatch.setattr(kept_files, "_gateway_log_end", inspect)
            for i in (1, 2, 3):
                with kept_files.transaction(tmp_path) as db:
                    assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
                    db.execute("UPDATE history SET v=? WHERE id=1", (i,))
                assert other.execute("SELECT v FROM history WHERE id=1").fetchone() == (i,)
            assert probes == []
            other.execute("PRAGMA wal_autocheckpoint=0")
            other.executemany("UPDATE history SET v=? WHERE id=1", ((i,) for i in range(996)))
            with kept_files.transaction(tmp_path) as db:
                db.execute("UPDATE history SET v=-1 WHERE id=1")
            assert probes == [32 + 1000 * (other.execute("PRAGMA page_size").fetchone()[0] + 24)]
    finally:
        kept_files.close_connections(tmp_path)


def test_node_read_looks_once_then_reopens(owner, history, monkeypatch):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore
    from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection
    from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope

    store = ImmutableNodeStore(owner, ("tree",))
    with store.connection(write=True) as db:
        history(db, "INSERT INTO nodes(name,raw,touched) SELECT i,x'41',i")
    checks = []
    original = Path.lstat

    def stat(path):
        if path == store.path:
            checks.append(path)
        return original(path)

    queries = []
    execute = TrackedSQLiteConnection.execute

    def observe(db, sql, *args):
        if "FROM nodes WHERE name" in sql:
            queries.append(sql)
        return execute(db, sql, *args)

    monkeypatch.setattr(TrackedSQLiteConnection, "execute", observe)
    monkeypatch.setattr(Path, "lstat", stat)
    with sqlite_connection_scope(True):
        for i in range(1, 7):
            assert ImmutableNodeStore(owner, ("tree",)).read(str(i), max_bytes=1) == b"A"
    assert len(checks) <= 2
    assert len(queries) == 6
    with sqlite_connection_scope(True), pytest.raises(ValueError, match="exceeds read budget"):
        store.read("1", max_bytes=0)
    old = store.path.with_suffix(".old")
    store.path.rename(old)
    with sqlite_connection_scope(True):
        assert store.read("1") is None
        store.save("1", b"B", ())
        assert store.read("1") == b"B"
    # 先收净这一代的日志，否则 SQLite 能用日志里的第一页恢复损坏的库头。
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    store.path.unlink()
    store.path.symlink_to(old)
    with sqlite_connection_scope(True), pytest.raises(NoFollowPathError):
        store.read("1")
    store.path.unlink()
    store.path.write_bytes(b"damaged" * 256)
    with sqlite_connection_scope(True), pytest.raises(sqlite3.DatabaseError):
        store.read("1")


@contextmanager
def one_reader(monkeypatch):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.io import sqlite_pool

    opened = []
    connect = sqlite_pool.open_budgeted_sqlite

    def track(*args, **kwargs):
        db = connect(*args, **kwargs)
        opened.append(db)
        return db

    with monkeypatch.context() as patch, step_looks.one_step():
        patch.setattr(sqlite_pool, "open_budgeted_sqlite", track)
        yield
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_owner_checks_sidefiles_again_after_directory_change(owner, history, monkeypatch):
    from agent_py_agent.agent.common import cache_freshness, step_looks
    from agent_py_agent.agent.local_storage import owner_read_index as index

    reader = index.OwnerReadIndex(owner)
    shard = reader._source_id("telemetry", ("calls",))
    with reader._database(create=True, write=True, shard=shard) as db, db:
        db.execute("BEGIN")
        history(db, "INSERT INTO ori_spans SELECT 's','g',i,i+1,'digest'")
    file = owner.joinpath(*reader._target(shard)[1])
    calls = []
    original = index.stat_regular_leaf

    def count(fd, name):
        calls.append(name)
        return original(fd, name)

    monkeypatch.setattr(index, "stat_regular_leaf", count)
    # 让目录跨过原来的粗时钟窗口，新增旁件时仍使用真实目录身份和时间。
    later = time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: later))
    with step_looks.one_step(), reader._database(write=True, shard=shard) as db:
        assert db.execute("SELECT stop FROM ori_spans WHERE sid='s' AND generation='g' AND start=5").fetchone()[0] == 6
    assert calls.count(file.name) == 4
    assert len(calls) <= 7
    with one_reader(monkeypatch):
        for i in range(1, 7):
            with reader._database(shard=shard) as db:
                db.execute("BEGIN")
                sql = "SELECT stop FROM ori_spans WHERE sid='s' AND generation='g' AND start=?"
                assert db.execute(sql, (i,)).fetchone()[0] == i + 1
    with closing(sqlite3.connect(file)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with step_looks.one_step(), pytest.raises(sqlite3.OperationalError, match="locked"), reader._database(shard=shard):
            pytest.fail("独占锁期间不能拿到读者")
    with step_looks.one_step(), pytest.raises(index._Issue, match="sqlite_sidefile_present"):
        with reader._database(shard=shard) as db:
            Path(str(file) + "-wal").touch(mode=0o600)


def test_monthly_readers_end_with_step_and_see_changes(tmp_path, history, monkeypatch):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.gateway_parts import runtime_file_retention as archive

    paths = SimpleNamespace(root=tmp_path)
    (tmp_path / "archive").mkdir(mode=0o700)
    path = tmp_path / "archive" / archive._RUNTIME_LOCATOR

    def read(name):
        return archive._lookup_monthly_file(paths, "input_receipts", name)

    def build():
        with closing(archive._index(paths, writable=True)) as db, db:
            history(db, "INSERT INTO files SELECT 'input_receipts',i,'202612','digest'")

    build()
    with one_reader(monkeypatch):
        for i in range(6):
            assert read(f"missing-{i}") is None
    path.rename(path.with_suffix(".old"))
    build()
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("INSERT INTO files VALUES('input_receipts','missing-0','bad','digest')")
        with step_looks.one_step(), pytest.raises(archive.DataCorruptionError, match="month_invalid"):
            read("missing-0")
        writer.execute("BEGIN EXCLUSIVE")
        with step_looks.one_step(), pytest.raises(sqlite3.OperationalError, match="locked"):
            read("missing-1")
        writer.execute("ROLLBACK")
        with step_looks.one_step():
            assert read("missing-1") is None
    path.write_bytes(b"broken" * 1024)
    with step_looks.one_step(), pytest.raises(sqlite3.DatabaseError):
        read("missing-1")


def test_first_token_turn_writes_summary_once(owner, history, monkeypatch):
    from agent_py_agent.agent.memory_archive import tokens

    with kept_files.transaction(owner, scope="user") as db:
        history(db, "INSERT INTO tok_summary SELECT 'memory_archive/tokens',i,0,'0',''")
    updates = []
    save = tokens._upsert_runtime_token_summary

    def count(db, root, session, summary):
        updates.append(summary["turn_count"])
        save(db, root, session, summary)

    monkeypatch.setattr(tokens, "_upsert_runtime_token_summary", count)
    for turn, total in (("a", 15), ("a", 15), ("b", 30)):
        usage = tokens.TurnTokenUsage("new", turn, 10, 2, 3, "2026-12-27")
        result = tokens.append_session_token_usage(owner, usage=usage)
        assert result["cumulative_tokens"] == total
    assert updates == [1, 2]
