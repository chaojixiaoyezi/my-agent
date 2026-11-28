"""宿主维护从只有旧运行文件的冷盘恢复容量，续点跨实例且每次只发表一页。"""

import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing

from agent_py_agent.agent.subagents.services.persistence import capacity_inventory_page as pages
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.test_hc65_owner_capacity_migration import (
    _wait_for_maintenance,
    _write_flat_legacy_run,
)
from agent_py_agent.tests.test_r3_owner_capacity_source import _maintenance


def test_owner_maintenance_recovers_run_without_an_existing_index(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    project = home.owner_workspace_dir / "runtime" / "workspaces" / "cold-legacy"
    task_path = _write_flat_legacy_run(project, "cold-running", "RUNNING")
    project_dir = task_path.parent.parent
    assert not (project_dir / oc.SubagentRunIndex.filename).exists()
    capacity = oc.owner_capacity_dir(home) / "capacity.sqlite3"
    assert not capacity.exists()

    caller = threading.current_thread()
    prepare_inventory = oc.SubagentRunIndex.prepare_inventory

    def observe_inventory(index):
        assert threading.current_thread() is not caller, "宿主维护拍不能同步预热项目库存"
        return prepare_inventory(index)

    monkeypatch.setattr(oc.SubagentRunIndex, "prepare_inventory", observe_inventory)
    try:
        state = {}
        for _ in range(32):
            state = _maintenance(home, state)
            _wait_for_maintenance(home)
            if capacity.is_file():
                with closing(sqlite3.connect(capacity.as_uri() + "?mode=ro", uri=True)) as db:
                    if db.execute("SELECT complete FROM projects WHERE path=?", (str(project_dir),)).fetchone() == (1,):
                        assert db.execute("SELECT run_id,active FROM occupancy WHERE project=?",
                                          (str(project_dir),)).fetchall() == [("cold-running", 1)]
                        return
        raise AssertionError(f"旧项目没有被宿主维护自行恢复，最后续点为 {state.get('capacity_source_cursor')}")
    finally:
        assert oc.shutdown_owner_capacity_maintenance(home.root)


def test_one_directory_page_outside_commit_and_resume_from_durable_cursor(tmp_path, monkeypatch):
    for run in ("run-a", "run-b", "run-c"):
        _write_flat_legacy_run(tmp_path, run, "RUNNING")
    workspace = tmp_path / "subagents"
    index = oc.SubagentRunIndex(workspace)
    in_commit = False
    calls = []

    def commit(write):
        nonlocal in_commit
        in_commit = True
        try:
            return write()
        finally:
            in_commit = False

    native_page = pages.bounded_directory.directory_page
    portable_page = pages.portable_directory_page

    def bounded(read):
        def observe(*args, **kwargs):
            assert not in_commit
            calls.append(1)
            return read(*args, **kwargs)
        return observe

    monkeypatch.setattr(pages.bounded_directory, "directory_page", bounded(native_page))
    monkeypatch.setattr(pages, "portable_directory_page", bounded(portable_page))
    for _ in range(6):
        assert pages.advance_capacity_inventory(index, commit, batch_size=1)
        if calls:
            break
    assert calls == [1]
    with index.committed() as db:
        progress = json.loads(db.execute("SELECT value FROM meta WHERE key=?", (pages._CURSOR,)).fetchone()[0])
        assert progress["phase"] == "directory" and progress["cursor"]

    result = subprocess.run([sys.executable, "-c", """
import json, sys
from pathlib import Path
from agent_py_agent.agent.subagents.services.persistence import capacity_inventory_page as pages
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
index = SubagentRunIndex(Path(sys.argv[1]))
with index.committed() as db:
    saved = json.loads(db.execute("SELECT value FROM meta WHERE key=?", (pages._CURSOR,)).fetchone()[0])["cursor"]
seen = []
native = pages.bounded_directory.native_directory_cursor_supported()
module, name = (pages.bounded_directory, "directory_page") if native else (pages, "portable_directory_page")
read = getattr(module, name)
def trace(*args, **kwargs):
    seen.append(args[1 if native else 2])
    return read(*args, **kwargs)
setattr(module, name, trace)
for _ in range(32):
    if index.coverage()['inventory_ready']:
        break
    assert pages.advance_capacity_inventory(index, lambda write: write(), batch_size=1)
assert seen[0] == saved, '子进程必须消费原目录续点'
assert index.coverage()['inventory_ready']
""", str(workspace)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    with index.committed() as db:
        assert db.execute("SELECT run_id FROM inventory ORDER BY run_id").fetchall() == [("run-a",), ("run-b",), ("run-c",)]


def test_refused_commit_and_superseded_page_do_not_advance_twice(tmp_path):
    _write_flat_legacy_run(tmp_path, "waiting", "RUNNING")
    index = oc.SubagentRunIndex(tmp_path / "subagents")

    def cursor():
        with index.committed() as db:
            return db.execute("SELECT value FROM meta WHERE key=?", (pages._CURSOR,)).fetchone()

    # C 在调用短写叶之前拒绝时，预读本身不发布任何进度。
    before = cursor()
    assert not pages.advance_capacity_inventory(index, lambda _write: False, batch_size=1)
    assert cursor() == before

    def competing_commit(first):
        assert pages.advance_capacity_inventory(index, lambda write: write(), batch_size=1)
        winner = cursor()
        assert winner != before
        assert not first()
        assert cursor() == winner
        return False

    assert not pages.advance_capacity_inventory(index, competing_commit, batch_size=1)
    assert not index.coverage()["inventory_ready"]
