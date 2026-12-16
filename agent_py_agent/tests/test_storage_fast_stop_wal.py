"""系统快速停写后仅操作本测试的两个临时库；进程发现、网关停服与安装均为替身。"""
from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import short_body_export
from agent_py_agent.agent.user_space import storage_handoff
from agent_py_agent.tests import test_short_body_rollback as rollback
from agent_py_agent.tests import test_storage_export_rerun as rerun
from agent_py_agent.tests import test_storage_wiring as wiring


def _commit(path, stack):
    db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)))
    assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("INSERT INTO metadata(key,value) VALUES ('test_export_tail','latest')")
    db.commit()
    return db


def _prepare(paths, case):
    if case == "killed":
        # 只有这一名一次性子写者，提交结束即自行退出，不取得或传入任何外部 PID。
        source = (
            "import os,signal,sys; from contextlib import ExitStack; from pathlib import Path; "
            "from agent_py_agent.tests.test_storage_fast_stop_wal import _commit; "
            "stack=ExitStack(); dbs=[_commit(Path(name), stack) for name in sys.argv[1:]]; "
            "os.kill(os.getpid(), signal.SIGKILL)"
        )
        result = subprocess.run([sys.executable, "-X", "gil=0", "-c", source, *map(str, paths)],
                                timeout=45)
        assert result.returncode == -signal.SIGKILL
    else:
        for path in paths:
            with ExitStack() as stack:
                db = _commit(path, stack)
                if case != "clean":
                    db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                if case == "shm_only":
                    assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)

    for path in paths:
        wal, shm = (Path(str(path) + suffix) for suffix in ("-wal", "-shm"))
        if case == "wal_only":
            shm.unlink()
        if case == "shm_only":
            assert wal.stat().st_size == 0
            wal.unlink()
        if case == "empty_shm":
            shm.write_bytes(b"")
        assert wal.exists() == (case not in {"shm_only", "clean"})
        assert shm.exists() == (case not in {"wal_only", "clean"})
        if wal.exists():
            assert wal.stat().st_size > 32
        if shm.exists():
            assert (shm.stat().st_size == 0) == (case == "empty_shm")


@pytest.mark.parametrize("case", ["clean", "killed", "wal_only", "shm_only", "empty_shm"])
def test_export_sees_latest_commit_in_both_databases(tmp_path, monkeypatch, capsys, case):
    cases = rollback._home(tmp_path, monkeypatch, False)
    root, before, paths, _ = cases[0]
    runtime = root / "runtime.db"
    local = root / "workspace/runtime/workspaces/ws/local_store/local.db"
    _prepare([runtime, local], case)
    seen = set()
    headers, run = storage_handoff.storage_headers, short_body_export._run

    def check(db, expected):
        path = Path(db.execute("PRAGMA database_list").fetchone()[2])
        if path == expected:
            current = db.execute("SELECT value FROM metadata WHERE key='test_export_tail'").fetchone()
            assert current is not None and current[0] == "latest"
            seen.add(path.name)

    def observe_headers(db):
        check(db, runtime)
        return headers(db)

    def observe_run(db, *args):
        check(db, local)
        return run(db, *args)

    monkeypatch.setattr(storage_handoff, "storage_headers", observe_headers)
    monkeypatch.setattr(short_body_export, "_run", observe_run)
    rc, steps = rerun._json(capsys)
    assert rc == 0, (steps[-1], seen)
    assert steps[-1]["reason"] == "ok" and seen == {"runtime.db", "local.db"}
    assert wiring.markers(root) == before and all(p.read_bytes() == b"abc" for p in paths[:6])
    home = tmp_path.resolve() / "data"
    snapshot = rerun._tree(home)
    rc, steps = rerun._json(capsys)
    assert (rc, steps[-1]["reason"]) == (0, "handed_off")
    assert snapshot == rerun._tree(home)
