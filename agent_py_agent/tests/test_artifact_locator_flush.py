"""同户的产物定位连接可复用，断电后的定位仍只认原登记。"""
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.tests.test_ask_flush import _sync_count

_OWNERS = ("local/main", "providers/feishu/users/ou_locator")


def _request(home, owner, run):
    root = home / "runs/2026-12-26" / run
    root.mkdir(parents=True)
    path = root / "answer.txt"
    path.write_text(run)
    return registry.ArtifactRegistration(root, path, run_id=run, task_id="task", agent_id=owner)


def _ref(home, artifact_id):
    with locator.connection(home) as db:
        return db.execute("SELECT root,run_id,task_id FROM refs WHERE artifact_id=?", (artifact_id,)).fetchone()


def _history(home, start, stop):
    with locator.connection(home) as db:
        db.execute("""WITH RECURSIVE ids(i) AS (VALUES (?) UNION ALL SELECT i+1 FROM ids WHERE i+1<?)
                      INSERT INTO refs SELECT 'old-'||i, 'runs/2026-12-25/'||i, 'run-'||i, 'task-'||i
                      FROM ids""", (start, stop))
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)


@pytest.mark.parametrize("owner", _OWNERS)
def test_locator_reuses_connection_and_reopens_replacement(tmp_path, monkeypatch, owner):
    home = tmp_path / "owners" / owner
    home.mkdir(parents=True)
    path = home.joinpath(*locator._PARTS)
    opened = []
    connect = locator.connect_projection_sqlite

    def count_open(path, *, timeout):
        opened.append(path)
        return connect(path, timeout=timeout)

    monkeypatch.setattr(locator, "connect_projection_sqlite", count_open)
    calls = _sync_count(monkeypatch)
    results = []
    with ThreadPoolExecutor(1) as pool:
        for start, stop in ((0, 45_000), (45_000, 450_000)):
            _history(home, start, stop)
            request = _request(home, owner, str(stop))
            opened.clear()
            calls.clear()
            record = registry.register_artifact(request)
            assert pool.submit(_ref, home, record.artifact_id).result() == (
                str(request.workspace_root.relative_to(home)), str(stop), "task")
            results.append((len(opened), len(calls)))
    print(owner, results)
    assert results == [(0, 1), (0, 1)]
    # 退役后置空和删库都不能借回旧行。新登记仍能写入定位。
    for empty in (True, False):
        retire_parked_runtime_connections(path)
        if empty:
            os.truncate(path, 0)
        else:
            path.unlink()
        opened.clear()
        assert _ref(home, record.artifact_id) is None
        assert opened == [path]
        found = registry.resolve_artifact_record(request.workspace_root, record.artifact_id)
        assert found == record
        record = registry.register_artifact(request)
        assert _ref(home, record.artifact_id)[1] == str(stop)
    retire_parked_runtime_connections(path)


@pytest.mark.parametrize("owner", _OWNERS)
def test_lookup_by_root_uses_only_original_registry(tmp_path, monkeypatch, owner):
    home = tmp_path / "owners" / owner
    request = _request(home, owner, "run")
    root = request.workspace_root
    calls = _sync_count(monkeypatch)
    record = registry.register_artifact(request)
    pending = home.joinpath(*locator._pending_parts(record.artifact_id, root))
    ledger = registry.registry_path(root)
    assert len(calls) == 1
    for empty in (False, True):
        locator.prepare_record(root, record)
        if empty:
            pending.write_bytes(b"")
        else:
            pending.unlink()
        with locator.connection(home) as db:
            db.execute("DELETE FROM refs WHERE artifact_id=?", (record.artifact_id,))
        assert _ref(home, record.artifact_id) is None
        assert registry.resolve_artifact_record(root, record.artifact_id) == record
        # 待办不能补造登记、把后来替换的正文当成旧版本。
        locator.prepare_record(root, record)
        ledger.unlink()
        if empty:
            ledger.touch()
        request.path.write_text("已换内容")
        assert registry.resolve_artifact_record(root, record.artifact_id) is None
        record = registry.register_artifact(request)
        assert registry.resolve_artifact_record(root, record.artifact_id) == record
    assert len(calls) == 3
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))


@pytest.mark.parametrize("owner", _OWNERS)
def test_empty_projection_installation(tmp_path, monkeypatch, owner):
    home = tmp_path / "owners" / owner
    request = _request(home, owner, "install")
    connect = locator.connect_projection_sqlite
    sql = []

    def trace(path, *, timeout):
        db = connect(path, timeout=timeout)
        db.set_trace_callback(sql.append)
        return db

    monkeypatch.setattr(locator, "connect_projection_sqlite", trace)
    record = registry.register_artifact(request)
    path = home.joinpath(*locator._PARTS)
    retire_parked_runtime_connections(path)
    first = list(sql)
    sql.clear()
    assert _ref(home, record.artifact_id)[1] == "install"
    with locator.connection(home) as db:
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    retire_parked_runtime_connections(path)
    assert "PRAGMA synchronous=OFF" not in sql
    start = first.index("PRAGMA synchronous=OFF")
    end = first.index("PRAGMA synchronous=NORMAL")
    assert start < first.index("PRAGMA journal_mode=WAL") < end
    assert not any(s.startswith(("INSERT", "UPDATE", "DELETE")) for s in first[start:end])
    assert any(s.startswith("INSERT INTO refs") for s in first[end:])


@pytest.mark.parametrize("owner", _OWNERS)
def test_projection_loses_unflushed_wal(tmp_path, owner):
    from agent_py_agent.tests.test_ask_flush import _cut_wal

    home = tmp_path / "owners" / owner
    path = home.joinpath(*locator._PARTS)
    for start, stop in ((0, 0), (0, 45_000), (45_000, 450_000)):
        if stop:
            _history(home, start, stop)
            with locator.connection(home) as db:
                assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        request = _request(home, owner, str(stop))
        record = registry.register_artifact(request)
        # 模拟未做关闭检查点就断电，新库连建表的 WAL 也可能一起消失。
        assert retire_parked_runtime_connections(path, damaged=True) == 1
        assert path.with_name(path.name + "-wal").stat().st_size > 0
        _cut_wal(path, 0)
        assert _ref(home, record.artifact_id) is None
        found = registry.resolve_artifact_record(request.workspace_root, record.artifact_id)
        assert found == record
        record = registry.register_artifact(request)
        assert _ref(home, record.artifact_id)[1] == str(stop)
        with locator.connection(home) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            if stop:
                assert db.execute("SELECT run_id FROM refs WHERE artifact_id=?", (f"old-{stop - 1}",)).fetchone() == (
                    f"run-{stop - 1}",)
        retire_parked_runtime_connections(path)
