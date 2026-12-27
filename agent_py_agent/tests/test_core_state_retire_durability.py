"""在真实状态库的提交和目录落盘边界直接退出，不给连接收尾或主动做检查点的机会。"""
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import decision_reach_counts as counts
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth, sqlite_owner_lane
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="退源需要排他改名")
_DOMAIN = core.DECISION
_SOURCE = _DOMAIN.sources[0].pattern
_EXIT = 78


def _migrate(root):
    return core.activate_core_state(
        root, ready=True, deadline_s=time.monotonic() + 60,
        proof_for=lambda domain: core.CoreStateMigration.proof_for(root, domain, None),
    )[_DOMAIN.name]


def _interrupt(root, stop):
    source = root / _SOURCE
    parent = source.parent.stat()
    commit = state.TrackedSQLiteConnection.commit
    sync = os.fsync
    phases = []

    def cut(point):
        if point == stop:
            os._exit(_EXIT)

    def observe_commit(db):
        main = db.execute("PRAGMA database_list").fetchone()[2]
        if main != str(root / state._FILE):
            return commit(db)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA synchronous").fetchone() == (2,)
        row = db.execute("SELECT phase FROM domain_sources WHERE domain=?", (_DOMAIN.name,)).fetchone()
        if not row or phases[-1:] == [row[0]]:
            return commit(db)
        phase = row[0]
        cut("before_" + phase)
        commit(db)
        phases.append(phase)
        cut("after_" + phase)

    def observe_sync(fd):
        if not os.path.samestat(parent, os.fstat(fd)):
            return sync(fd)
        if phases == ["retained", "retiring"]:
            step = "rename"
        else:
            assert phases == ["retained", "retiring", "verified"]
            step = "remove" if source.with_suffix(".json.lock").exists() else "unlock"
        cut("before_sync_" + step)
        sync(fd)
        cut("after_sync_" + step)

    # 仅在子进程中插入断点，提交、目录同步、改名和删除都走原实现。
    state.TrackedSQLiteConnection.commit = observe_commit
    os.fsync = observe_sync
    with sqlite_owner_lane(root):
        raise AssertionError((stop, _migrate(root), phases))


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_retire"])
def owner(tmp_path, request):
    root = tmp_path.resolve() / "owners" / request.param
    root.mkdir(mode=0o700, parents=True)
    runtime = root / "runtime.db"
    ensure_private_sqlite_birth(runtime)
    RuntimeRepository(runtime)
    assert raise_storage_generation(runtime)
    hour = str(int(time.time() // 3600) * 3600)
    doc = {"schema": counts.SCHEMA, "hours": {hour: {"planning": {"called": 1000}}}, "extra": ["保留"]}
    json_io.write_private_json_file_atomic(root / _SOURCE, doc)
    return root, doc


def _on_disk(root):
    with closing(sqlite3.connect((root / state._FILE).as_uri() + "?mode=rw", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='domain_sources'").fetchone():
            return None, None
        phase, = db.execute("SELECT phase FROM domain_sources WHERE domain=?", (_DOMAIN.name,)).fetchone()
        return phase, core.Snapshot(1, state._read_all(db, _DOMAIN), "").payload(_DOMAIN)


@pytest.mark.parametrize(("stop", "phase", "location"), [
    ("before_retained", None, "original"),
    ("after_retained", "retained", "original"),
    ("before_retiring", "retained", "original"),
    ("after_retiring", "retiring", "original"),
    ("before_sync_rename", "retiring", "aside"),
    ("after_sync_rename", "retiring", "aside"),
    ("before_verified", "retiring", "aside"),
    ("after_verified", "verified", "aside"),
    ("before_sync_remove", "verified", "db"),
    ("after_sync_remove", "verified", "db"),
    ("before_sync_unlock", "verified", "db"),
    ("after_sync_unlock", "verified", "db"),
    ("before_retired", "verified", "db"),
    ("after_retired", "retired", "db"),
])
def test_kill_at_each_commit_and_directory_sync(owner, stop, phase, location):
    root, doc = owner
    command = ("import sys; from pathlib import Path; "
               "from agent_py_agent.tests.test_core_state_retire_durability import _interrupt; "
               "_interrupt(Path(sys.argv[1]), sys.argv[2])")
    child = subprocess.run([sys.executable, "-c", command, str(root), stop], timeout=60)
    assert child.returncode == _EXIT
    source = root / _SOURCE
    asides = list(source.parent.glob(source.name + ".retiring-*"))
    assert source.exists() == (location == "original")
    assert len(asides) == int(location == "aside")
    if location != "db":
        assert json.loads((source if source.exists() else asides[0]).read_bytes()) == doc
    assert _on_disk(root) == (phase, doc if phase else None)
    _migrate(root)
    assert _on_disk(root) == ("retired", doc)
    assert core.Snapshot(*state.read_snapshot(root, _DOMAIN)).payload(_DOMAIN) == doc
    assert not source.exists() and not list(source.parent.glob(source.name + ".retiring-*"))
