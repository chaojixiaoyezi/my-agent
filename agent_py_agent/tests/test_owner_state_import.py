"""只用临时双户和无外部效果的玩具域，保留全部原件。"""
from __future__ import annotations

import json
import logging
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth, sqlite_owner_lane
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_state as state


def _decode(name, source):
    if name.endswith(".json"):
        rows = json.loads(source)
    else:
        rows = source.execute("SELECT k,v,data FROM entries")
    return (state.Row(key, rev, value.encode()) for key, rev, value in rows)


def _verify(name, source):
    if name.endswith(".json"):
        rows = json.loads(source.decode())
    else:
        rows = source.execute("SELECT * FROM entries ORDER BY k").fetchall()
    return state.canonical_digest(state.Row(key, rev, value.encode()) for key, rev, value in rows)


def _export(rows):
    raise NotImplementedError("导出属于后续包")


TOY = state.Domain("toy", 1, (state.Source("old/*.json"), state.Source("tiny.db", sqlite=True)),
                   _decode, _verify, _export)
STATE = "owner_state.sqlite3"
RUNTIME = "runtime.db"
A = "old/a.json"
B = "old/b.json"
SQL = "tiny.db"


def _revision(path, key, rev):
    path.write_text(json.dumps([[key, rev, f"value{rev}"]]))
    path.chmod(0o600)


def _sources(home):
    (home / "old").mkdir(mode=0o700)
    _revision(home / A, "alpha", 1)
    _revision(home / B, "beta", 1)
    ensure_private_sqlite_birth(home / SQL)
    with closing(sqlite3.connect(home / SQL)) as db:
        db.execute("CREATE TABLE entries(k TEXT PRIMARY KEY,v INTEGER,data TEXT)")
        db.execute("INSERT INTO entries VALUES('gamma',1,'value1')")
        db.commit()


@pytest.fixture(params=["local/main", "providers/feishu/users/toy_visitor"])
def home(tmp_path, request):
    root = tmp_path.resolve() / "owners" / request.param
    root.mkdir(mode=0o700, parents=True)
    ensure_private_sqlite_birth(root / RUNTIME)
    RuntimeRepository(root / RUNTIME)
    _sources(root)
    return root


def _query(path: Path, sql):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql).fetchall()


def _marks(home):
    return dict(_query(home / RUNTIME, "SELECT key,value FROM metadata WHERE key LIKE 'owner_state_%'"))


def _rows(home):
    return _query(home / STATE, "SELECT key,revision,value FROM toy_rows ORDER BY key")


def _activate(home, domain=TOY):
    return state.activate(home, domain, ready=True)


def test_gate_first_import_and_stable_replay(home, caplog):
    caplog.set_level(logging.INFO)
    assert state.activate(home, TOY, reason="old_runtime").state == "fenced"
    assert "old_runtime" in caplog.text
    assert not (home / STATE).exists() and not _marks(home)
    old = {name: (home / name).read_bytes() for name in (A, B, SQL)}
    with sqlite_owner_lane(home):
        assert _activate(home) == state.Result("imported", 1, True, 3)
        assert _activate(home) == state.Result("imported", 1, False, 3)
        with state._owner(home) as owner:
            with state._state(owner, state._admit(owner)) as (db, empty):
                assert not empty
                for setting, expected in [("journal_mode", "wal"), ("synchronous", 2), ("foreign_keys", 1)]:
                    assert db.execute(f"PRAGMA {setting}").fetchone()[0] == expected
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] > 0
                assert db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] > 0
    assert stat.S_IMODE((home / STATE).stat().st_mode) == 0o600
    assert not (home / f"{STATE}.generation.lock").exists()
    [(name, layout, phase, epoch, rev)] = _query(home / STATE, "SELECT domain,layout_version,state,epoch,rev FROM meta")
    assert (name, layout, phase, rev) == ("toy", 1, "imported", 1)
    assert _marks(home) == {"owner_state_epoch": epoch}
    assert _rows(home) == [(key, 1, b"value1") for key in ("alpha", "beta", "gamma")]
    manifest = _query(home / STATE,
                      "SELECT source,dev,ino,size,mtime_ns,sha256,row_count,digest,phase FROM domain_sources")
    assert len(manifest) == 3
    for path, dev, ino, size, mtime, sha, count, digest, status in manifest:
        info = (home / path).stat()
        assert (dev, ino, size, mtime) == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        assert (len(sha), count, len(digest), status) == (64, 1, 64, "retained")
        assert (home / path).read_bytes() == old[path]


def test_idle_owner_with_runtime_gets_no_new_files(home):
    empty = replace(TOY, sources=(state.Source("none/*.json"), state.Source("none/database.db", sqlite=True)))
    before = set(home.iterdir())
    assert _activate(home, empty) == state.Result("idle")
    assert set(home.iterdir()) == before
    assert not (home / STATE).exists() and not _marks(home)


def test_unverified_never_admitted(home):
    with pytest.raises(state.OwnerStateError, match="DIGEST_MISMATCH"):
        _activate(home, replace(TOY, verifier=lambda name, value: (0, "")))
    assert not (home / STATE).exists() and not _marks(home)


class _Interrupted(RuntimeError):
    pass


@pytest.mark.parametrize("step", ["ensure_private_sqlite_birth", "_bump", "_publish", "_confirm", "_stamp"])
def test_recovery_order(home, monkeypatch, step):
    original = getattr(state, step)
    calls = 0

    def interrupt(*args, **kwargs):
        nonlocal calls
        calls += 1
        if step != "_stamp" or calls == 5:
            raise _Interrupted
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(state, step, interrupt)
        with pytest.raises(_Interrupted):
            _activate(home)
    committed = step in ("_publish", "_confirm", "_stamp")
    confirmed = step in ("_confirm", "_stamp")
    if step == "ensure_private_sqlite_birth":
        assert not (home / STATE).exists()
    elif committed:
        assert len(_rows(home)) == 3
    else:
        assert _query(home / STATE, "SELECT name FROM sqlite_master") == []
    if confirmed:
        assert list(_marks(home)) == ["owner_state_epoch"]
    else:
        assert list(_marks(home)) == ["owner_state_preparing"]
        with pytest.raises(state.OwnerStateError, match="NOT_CONFIRMED"):
            state.write_rows(home, TOY, (), expected_rev=1, ready=True)
    assert _activate(home) == state.Result("imported", 1, not committed, 3)
    assert len(_rows(home)) == 3
    assert list(_marks(home)) == ["owner_state_epoch"]
    assert all((home / name).exists() for name in (A, B, SQL))


def test_revision_at_confirmation_and_wal_delta(home, monkeypatch):
    confirm = state._confirm

    def next_version(*args):
        # 正常版本推进：上一事务和首份见证已提交，此时未持有任何源句柄或写事务。
        subprocess.run([sys.executable, "-X", "gil=0", "-c",
                        "import sys; from pathlib import Path; "
                        "from agent_py_agent.tests.test_owner_state_import import _revision; "
                        "_revision(Path(sys.argv[1]), 'alpha', 2)", str(home / A)],
                       timeout=30, check=True)
        return confirm(*args)

    with monkeypatch.context() as patch:
        patch.setattr(state, "_confirm", next_version)
        assert _activate(home) == state.Result("delta_pending", 2, True, 3)
    assert (home / A).exists() and _rows(home)[0][1] == 1
    with pytest.raises(state.OwnerStateError, match="DELTA_PENDING"):
        state.write_rows(home, TOY, (), expected_rev=2, ready=True)
    assert _activate(home) == state.Result("imported", 3, True, 3)
    assert _rows(home)[0] == ("alpha", 2, b"value2")
    with closing(sqlite3.connect(home / SQL)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE entries SET v=2,data='value2'")
        writer.commit()
        assert (home / "tiny.db-wal").stat().st_size > 0
        assert _activate(home).changed
        assert _rows(home)[-1] == ("gamma", 2, b"value2")


@contextmanager
def _aside(path):
    saved = path.with_name(path.name + ".held")
    path.rename(saved)
    try:
        yield
    finally:
        assert not path.exists()
        saved.rename(path)


def test_reappearing_source_and_cas(home, caplog):
    caplog.set_level(logging.INFO)
    first = _activate(home)
    with _aside(home / B):
        assert _activate(home).retained == 2
        assert len(_rows(home)) == 3
    _revision(home / B, "beta", 3)
    current = _activate(home)
    assert "SOURCE_REAPPEARED" in caplog.text and _rows(home)[1][1] == 3
    batch = [state.Row("alpha", 5, b"value5")]
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT"):
        state.write_rows(home, TOY, batch, expected_rev=first.rev, ready=True)
    assert _rows(home)[0][1] == 1
    rev = state.write_rows(home, TOY, batch, expected_rev=current.rev, ready=True)
    assert rev == current.rev + 1
    assert state.write_rows(home, TOY, batch, expected_rev=rev, ready=True) == rev
    _revision(home / A, "alpha", 2)
    current = _activate(home)
    assert _rows(home)[0][1] == 5
    with pytest.raises(state.OwnerStateError, match="ROW_CONFLICT"):
        state.write_rows(home, TOY, [state.Row("alpha", 6, b"new"), state.Row("beta", 3, b"different")],
                         expected_rev=current.rev, ready=True)
    assert _rows(home)[0][1] == 5
    assert _activate(home).rev == current.rev


def test_exactly_one_revision_wins(home):
    _activate(home)
    _revision(home / A, "alpha", 2)
    assert _activate(home).rev == 2
    (home / A).write_text(json.dumps([["alpha", 2, "other"]]))
    with pytest.raises(state.OwnerStateError, match="ROW_CONFLICT"):
        _activate(home)
    assert _rows(home)[0] == ("alpha", 2, b"value2")
    assert (home / A).exists()
    assert _query(home / STATE, "SELECT rev FROM meta") == [(2,)]


def test_two_domains_one_witness(home):
    _activate(home)
    first = _marks(home)
    second = replace(TOY, name="other", sources=(state.Source(A),))
    assert _activate(home, second).retained == 1
    assert _query(home / STATE, "SELECT key FROM other_rows") == [("alpha",)]
    assert _query(home / STATE, "SELECT committed_rev FROM owner_header") == [(2,)]
    assert _marks(home) == first
    with pytest.raises(state.OwnerStateError, match="LAYOUT_OR_EPOCH_MISMATCH"):
        _activate(home, replace(TOY, layout_version=2))
    assert not _activate(home).changed


@pytest.mark.parametrize(("filename", "reason"), [(STATE, "MISSING_WITH_WITNESS"), (RUNTIME, "WITNESS_DB_MISSING")])
def test_missing_database_blocks_without_creation(home, filename, reason):
    _activate(home)
    with _aside(home / filename), pytest.raises(state.OwnerStateError, match=reason):
        _activate(home)
    assert not _activate(home).changed


def test_private_permissions(home):
    _activate(home)
    path = home / STATE
    try:
        path.chmod(0o400)
        with pytest.raises(state.OwnerStateError, match="MISSING_WITH_WITNESS"):
            _activate(home)
    finally:
        path.chmod(0o600)
    assert not _activate(home).changed


def test_two_normal_importers(home):
    # 286 起见证读与建库遇忙返回 busy；调用方按契约有界重试，busy 本身不算导入。
    command = [sys.executable, "-X", "gil=0", "-c",
               "import sys, time\nfrom pathlib import Path\n"
               "from agent_py_agent.tests.test_owner_state_import import _activate\n"
               "for _ in range(64):\n    r = _activate(Path(sys.argv[1]))\n"
               "    if r.state != 'busy':\n        break\n    time.sleep(0.05)\n"
               "print(r.state, r.rev, int(r.changed))", str(home)]
    children = []
    try:
        for _ in range(2):
            children.append(subprocess.Popen(command, stdout=subprocess.PIPE, text=True))
        results = [child.communicate(timeout=30)[0].strip() for child in children]
        assert all(child.returncode == 0 for child in children)
        assert sorted(results) == ["imported 1 0", "imported 1 1"]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    assert not _activate(home).changed and len(_rows(home)) == 3


def test_bounded_idle_pass(tmp_path, capsys):
    owners = tmp_path.resolve() / "owners"
    roots = [owners / "local/main", *(owners / f"providers/feishu/users/toy_{i}" for i in range(999))]
    for root in roots:
        root.mkdir(mode=0o700, parents=True)
    cursor = state.Cursor()
    counts, times = [], []
    while not cursor.done:
        started = time.monotonic_ns()
        cursor, results = state.advance_slice(owners, TOY, cursor=cursor, limit=64, ready=True)
        times.append(round((time.monotonic_ns() - started) / 1e6, 3))
        counts.append(len(results))
        assert len(results) <= 64 and all(r.state == "idle" for r in results)
        assert len(counts) < 48
    assert sum(counts) == 1000
    assert state.advance_slice(owners, TOY, cursor=cursor, limit=64, ready=True) == (cursor, ())
    assert all(not list(root.iterdir()) for root in roots)
    with capsys.disabled():
        print("owner_slices", counts, "ms", times)


def test_transiently_unlinked_wal_reads_as_busy(home, monkeypatch):
    # 289 第 43 对：另一进程最后一个连接关闭、SQLite 正摘除 -wal 时被观测到无链接；应为忙，不是状态库丢失。
    from agent_py_agent.agent.io import readonly_sqlite

    assert _activate(home).state == "imported"
    real = readonly_sqlite._regular_file_stat

    def unlinking(path, **kwargs):
        if path.name in (STATE + "-wal", STATE + "-shm") and kwargs.get("transient_unlinked"):
            raise BlockingIOError(11, "readonly SQLite sidefile unlinked during observation")
        return real(path, **kwargs)

    monkeypatch.setattr(readonly_sqlite, "_regular_file_stat", unlinking)
    monkeypatch.setattr(state, "_regular_file_stat", unlinking)
    assert _activate(home).state == "busy"
    monkeypatch.undo()
    assert not _activate(home).changed and len(_rows(home)) == 3
