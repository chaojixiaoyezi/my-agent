"""Cold-WAL visibility across two independent SQLite processes, on new test data only."""
from __future__ import annotations

import os
import stat
import subprocess
import sys

import pytest

from agent_py_agent.agent.gateway_parts import inbox_fairness as ledger
from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.tests.test_r5_dispatch_cold_wal import _OWNERS, _check_cold, _ledger_home, _wait

_WRITER = """import sqlite3, sys
db = sqlite3.connect(sys.argv[1], uri=True, timeout=2)
try:
    with db:
        row = db.execute("UPDATE inbox_reservations SET probe_at=probe_at-3300 WHERE request_id=? AND owner=?",
                         ("synthetic", sys.argv[2]))
        assert row.rowcount == 1
finally:
    db.close()
"""


@pytest.mark.parametrize("owner", _OWNERS)
def test_cold_commit_from_independent_writer(tmp_path, owner, monkeypatch):
    monkeypatch.setattr(ledger, "_ledger_return_wait", lambda paths: 5.0)
    monkeypatch.setattr(ledger, "_original_process_is_gone", lambda *a: pytest.fail("unexpected process check"))
    paths = _ledger_home(tmp_path, owner)
    path = ledger._ledger(paths)
    sqlite_pool.discard_budgeted_writer(path)
    _check_cold(path)
    assert _wait(paths) > 1800
    before = pending.database_files_stamp(path)
    assert before is not None
    assert ledger._ledger_idle_proof(paths)[0] is None
    token = pending.projection_write_token(before[0])
    _check_cold(path)
    assert path.resolve(strict=True) == tmp_path.resolve() / owner / "gateway/requests/inbox-admission.sqlite3"
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if hasattr(os, "geteuid"):
        assert info.st_uid == os.geteuid()
    options = ["-X", "gil=0"] if not getattr(sys, "_is_gil_enabled", lambda: True)() else []
    subprocess.run(
        [sys.executable, "-S", "-B", "-P", *options, "-c", _WRITER, path.as_uri() + "?mode=rw", owner],
        check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, cwd=tmp_path,
        env={"HOME": str(tmp_path), "MY_AGENT_HOME": str(tmp_path), "TMPDIR": str(tmp_path)}, timeout=15,
    )
    _check_cold(path)
    assert pending.projection_write_token(before[0]) is token
    assert pending.database_files_stamp(path) not in (None, before)
    assert 180 < _wait(paths) <= 300
