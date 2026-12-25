"""每问一句都写的几类记录：没有人看的变更号不写，名次没变的行不写；真有人问，答案照样对。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent import run_intent_index as intents
from agent_py_agent.agent.memory_archive import runtime_fact_source as facts
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

KEPT_VIEW = False
HOMES = {"local": "owners/local/main", "feishu": "owners/providers/feishu/users/ou_pages"}
QUIET = {
    "user_context_bundle": "memory_archive/snapshots/context_bundles/2026-12-24/one.json",
    "user_context_calibration": "data/context/calibration.json",
    "user_runtime_fact_task": "memory_archive/runtime_facts/one/task.json",
    "user_token_ledger": "memory_archive/tokens/one.json",
}


@pytest.fixture(params=sorted(HOMES))
def home(request, tmp_path):
    root = tmp_path / HOMES[request.param]
    root.mkdir(parents=True)
    with kept_files.writable_process_scope(True):
        RuntimeRepository(runtime_db_path(root))
        with closing(sqlite3.connect(runtime_db_path(root))) as keeper:  # 日志文件一直在，才数得出每笔写了几页
            keeper.execute("SELECT count(*) FROM kept_files").fetchone()
            yield root
        kept_files.close_connections(root)


def _pages(home, work):
    """这一笔提交往日志里写了几页。"""
    wal = Path(f"{runtime_db_path(home)}-wal")
    before = wal.stat().st_size
    work()
    return (wal.stat().st_size - before) // (4096 + 24)


def _changes(home, family):
    with closing(sqlite3.connect(runtime_db_path(home))) as db:
        return db.execute("SELECT changes FROM kept_families WHERE family=?", (family,)).fetchone()[0]


def test_only_the_families_nobody_watches_go_without_a_number():
    assert {family.name for family in FAMILIES.values() if not family.counted} == set(QUIET)


@pytest.mark.parametrize("family", QUIET)
def test_a_write_costs_one_page_and_whoever_asks_still_sees_it(home, family):
    path = home / QUIET[family]
    kept_files.write(path, b'{"n":0}')
    before, seen, revisions = _changes(home, family), [kept_files.change_token(path.parent)], [kept_files.stat(path).revision]
    for n in range(1, 4):
        assert _pages(home, lambda n=n: kept_files.write(path, b'{"n":%d}' % n)) == 1
        seen.append(kept_files.change_token(path.parent))
        revisions.append(kept_files.stat(path).revision)
    assert _changes(home, family) == before
    kept_files.remove(path)
    seen.append(kept_files.change_token(path.parent))
    kept_files.write(path, b'{"n":0}')
    seen.append(kept_files.change_token(path.parent))
    revisions.append(kept_files.stat(path).revision)
    assert len(set(seen)) == len(seen) and revisions == sorted(set(revisions))
    with kept_files.readonly_probe_scope(home):
        assert kept_files.change_token(path.parent) == seen[-1]


@pytest.mark.parametrize("family", QUIET)
def test_the_mark_that_the_family_moved_in_comes_back_with_the_next_write(home, family):
    path = home / QUIET[family]
    kept_files.write(path, b"{}")
    with kept_files.transaction(home, scope="user") as conn:
        conn.execute("DELETE FROM kept_families WHERE family=?", (family,))
    kept_files.write(path, b'{"n":1}')
    kept_files.close_connections(home)
    with kept_files.readonly_probe_scope(home):
        assert kept_files.read(path) == b'{"n":1}'


def _fact(home, name, stamp):
    root = home / "memory_archive/runtime_facts"
    with kept_files.transaction(home, scope="user"):
        kept_files.write(root / name / "task.json", b'{"at":%d}' % stamp, mtime_ns=stamp)
        intents.update_locator(root, name, {"request_id": name, "run_id": f"run-{name}"}, limit=3, updated_at_ns=stamp)


def _order(home):
    rows, errors = intents.read_locator(home / "memory_archive/runtime_facts", limit=3)
    assert not errors
    return [row["directory"] for row in rows]


def test_the_newest_run_keeps_its_place_without_being_written_again(home):
    for at, name in enumerate(("a", "b", "c"), 1):
        _fact(home, name, at)
    assert _pages(home, lambda: _fact(home, "c", 10)) == 1
    assert _order(home) == ["c", "b", "a"]
    _fact(home, "a", 11)
    assert _order(home) == ["a", "c", "b"]
    _fact(home, "d", 12)
    assert _order(home) == ["d", "a", "c"]
    _fact(home, "d", 12)
    _fact(home, "e", 12)
    assert _order(home) == ["e", "d", "a"]


def test_the_same_progress_twice_is_still_written_once(home):
    request = facts.RuntimeFactSourceRequest(root=home, request_id="turn", run_id="run", status="running", durable=False)
    facts.write_runtime_fact_source(request)
    facts.write_runtime_fact_source(request)
    task = home / "memory_archive/runtime_facts/turn/task.json"
    raw = kept_files.read(task)
    assert _order(home) == ["turn"]
    row = {"payload": raw, "stamp": kept_files.stat(task).st_mtime_ns}
    assert facts._kept_progress_unchanged(task.parent.parent, "turn", row["payload"], row["stamp"], raw)
    assert facts._kept_progress_unchanged(task.parent.parent, "turn", row["payload"], row["stamp"] + 5, raw)
    _fact(home, "later", row["stamp"] + 9)
    assert not facts._kept_progress_unchanged(task.parent.parent, "turn", row["payload"], row["stamp"] + 5, raw)
