"""在两档历史上按真实读写入口数调用，下一步重新判断库和观测。"""
import sqlite3
from contextlib import closing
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
