"""Generation mirrors never own creation or retirement. Only synthetic lifecycle records here."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.subagents import coordination as cg
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state

TREE = Path(__file__).resolve().parents[2]
OWNERS = ("local/main", "providers/feishu/users/synthetic-k7")
RELEASES = ("155d6e71a514093a82a6c9c988487b53176a606f", "1c0e8c325dd6332915bf5089c6e300bef8e35d44")


def _setup(tmp, owner):
    home = tmp.resolve() / "owners" / owner
    runtime = home / "workspace/runtime/workspaces/example"
    workspace = runtime / "subagents"
    workspace.mkdir(parents=True, mode=0o700)
    db = home / "runtime.db"
    ensure_private_sqlite_birth(db)
    RuntimeRepository(db)
    assert raise_storage_generation(db)
    write_private_json_file_atomic(home / core.CURSOR.sources[0].pattern, {"example": {"after": "a"}})
    assert state.activate(home, core.CURSOR, ready=True).state == "imported"
    loc = runtime / "local_store"
    loc.mkdir(mode=0o700)
    with closing(sqlite3.connect(loc / "local.db")) as conn:
        conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT)")
        conn.execute("INSERT INTO metadata VALUES('events_db_identity',?)", ("a" * 32,))
        conn.commit()
    (loc / "local.db").chmod(0o600)
    return home, workspace


@pytest.fixture(params=OWNERS)
def scope(tmp_path, request):
    return _setup(tmp_path, request.param)


def _key(root):
    return json.dumps(["root", root] if root else ["workspace_epoch"], separators=(",", ":"))


def _head(home, root):
    with closing(sqlite3.connect((home / "owner_state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT n.physical_owner,e.revision,e.value FROM fr_namespace n JOIN fr_entity e "
                          "ON n.id=e.ns WHERE n.domain='w_root_lock' AND e.canonical_key=? AND e.deleted=0",
                          (_key(root),)).fetchall()
    assert len(rows) <= 1
    return (rows[0][0], rows[0][1], json.loads(rows[0][2])) if rows else (None, 0, None)


def _stamp(path):
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return [s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns]


def _source_paths(ws, anchor):
    digest = hashlib.sha256(anchor.encode()).hexdigest()
    return ws / ".creation-roots" / digest[:2] / digest, ws / ".create-subagents.guard"


def _matches(home, ws, anchor, phase):
    r, w = _source_paths(ws, anchor)
    value = _head(home, anchor)[2]
    assert value is not None, "missing committed legacy root mirror"
    assert value["root_generation"] == _stamp(r)
    ident = _stamp(r.with_suffix(".lock"))
    assert value["lock_identity"] == (ident[:2] if ident else None)
    assert value["state"] == phase
    shared = _head(home, "")[2]
    assert shared is not None
    assert shared["workspace_generation"] == _stamp(w)
    assert shared["exclusive_generation"] == _stamp(ws / ".creation-exclusive-generation.lock")
    return value


def _publish(ws, root):
    with cg.subagent_root_creation_guard(ws, root):
        cg.note_creation_commit(ws)


def test_lifecycle_matches_files_at_every_boundary(scope):
    home, ws = scope
    anchor = "bound-parent"
    before = cg.creation_generation(ws, root_id=anchor)
    assert before[1:] == (None, None) and _head(home, anchor)[1] == 0
    with cg.subagent_root_creation_guard(ws, anchor):
        _matches(home, ws, anchor, "prepared")
        cg.note_creation_commit(ws)
    published = _matches(home, ws, anchor, "published")
    assert published["reservation"] is not None
    with cg.subagent_creation_guard(ws):
        cg.note_creation_commit(ws)
    _matches(home, ws, anchor, "published")
    assert cg.creation_generation(ws, root_id=anchor)[1:] != before[1:]
    assert cg.retire_subagent_creation_root(ws, anchor, verified_inactive=lambda: nullcontext(True))
    closed = _matches(home, ws, anchor, "closed")
    assert closed["reservation"] == published["reservation"]
    assert not cg.creation_root_sidecars_exist(ws, anchor)


def test_two_competing_preparations_one_commit_and_one_generation(scope):
    home, ws = scope
    root = "same-root"
    with cg.pinned_creation_generation(ws, root_id=root) as expected:
        def publish_if_current(_):
            with cg.subagent_root_creation_guard(ws, root):
                if cg.creation_generation(ws, root_id=root) != expected:
                    return False
                cg.note_creation_commit(ws)
                return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(publish_if_current, range(2))) == [False, True]
    _matches(home, ws, root, "published")


def test_busy_parent_close_leaves_child_and_does_not_grant_retirement(scope):
    home, ws = scope
    root = "late-child"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with cg.subagent_root_creation_guard(ws, root):
            parent = pool.submit(cg.retire_subagent_creation_root, ws, root,
                                 verified_inactive=lambda: pytest.fail("parent must not pass the busy barrier"))
            assert not parent.result(timeout=10)
            cg.note_creation_commit(ws)
        _matches(home, ws, root, "published")
        assert not cg.retire_subagent_creation_root(ws, root, verified_inactive=lambda: nullcontext(False))
        _matches(home, ws, root, "published")


def test_normal_manager_records_the_actual_creating_parent_and_reservation(scope):
    from agent_py_agent.agent.subagents.manager import SubAgentManager

    home, ws = scope
    manager = SubAgentManager(ws, owner_home_dir=str(home))
    # Durable task creation only: never dispatch or start a runner.
    parent = manager.create_run(goal="Synthetic parent")
    middle = manager.create_run(goal="Synthetic middle", parent_id=parent.id, root_id=parent.id)
    with manager.root_creation_guard(parent.id):
        child = manager.create_run(goal="Synthetic child", parent_id=middle.id, root_id=parent.id)
        manager.create_run(goal="Synthetic sibling", parent_id=parent.id, root_id=parent.id)
    head = _matches(home, ws, parent.id, "published")
    assert head["creating_parent"] == middle.id and head["creator_run"] == child.id
    assert manager.load(child.id).parent_id == middle.id


_DIE_AFTER_FILES = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.subagents import coordination as cg
assert Path(cg.__file__).resolve().is_relative_to(Path.cwd())
ws = Path(sys.argv[1])
original = cg._bump_creation_generation
def commit(path):
    original(path)
    if path == ws / '.create-subagents.guard':
        os._exit(87)
cg._bump_creation_generation = commit
with cg.subagent_root_creation_guard(ws, 'recover'):
    cg.note_creation_commit(ws)
"""


def _child(tree, script, *args):
    return subprocess.run([sys.executable, "-X", "gil=0", "-c", script, *map(str, args)],
                          cwd=tree, env=dict(os.environ, PYTHONPATH=str(tree)), timeout=90, check=False)


def test_crash_after_files_repairs_once_without_writing_the_files_again(scope, caplog):
    home, ws = scope
    assert _child(TREE, _DIE_AFTER_FILES, ws).returncode == 87
    root_path, project = _source_paths(ws, "recover")
    identities = [_stamp(p) for p in (root_path, root_path.with_suffix(".lock"), project)]
    assert all(identities)
    with caplog.at_level(logging.WARNING):
        cg.creation_generation(ws, root_id="recover")
    _matches(home, ws, "recover", "published")
    assert "ROOT_ROW_DIVERGED" in caplog.text
    revision = _head(home, "recover")[1]
    assert cg.creation_root_sidecars_exist(ws, "recover")
    assert _head(home, "recover")[1] == revision
    assert [_stamp(p) for p in (root_path, root_path.with_suffix(".lock"), project)] == identities


def test_equal_anchors_in_two_physical_owners_are_independent(tmp_path):
    a, b = (_setup(tmp_path, owner) for owner in OWNERS)
    for _home, ws in (a, b):
        _publish(ws, "same")
    a_head, b_head = (_head(home, "same") for home, _ws in (a, b))
    assert a_head[1] and b_head[1] and a_head[0] != b_head[0]
    assert cg.retire_subagent_creation_root(a[1], "same", verified_inactive=lambda: nullcontext(True))
    _matches(*a, "same", "closed")
    _matches(*b, "same", "published")
    assert _head(b[0], "same") == b_head


def test_original_per_root_names_and_bytes(scope):
    _home, ws = scope
    root, _ = _source_paths(ws, "format")
    _publish(ws, "format")
    assert {p for p in (ws / ".creation-roots").rglob("*") if p.is_file()} == {root, root.with_suffix(".lock")}
    assert root.read_bytes() == b"{}" + b"\n" and root.with_suffix(".lock").read_bytes() == b""
    first = root.with_suffix(".lock").stat().st_ino
    _publish(ws, "format")
    assert root.with_suffix(".lock").stat().st_ino == first


@pytest.fixture(scope="module", params=RELEASES, ids=("1208", "1217.1"))
def old_tree(tmp_path_factory, request):
    if not (TREE / ".git").exists():
        pytest.skip("release checks require the exact local Git objects")
    commit = request.param
    dest = tmp_path_factory.mktemp("k7-old-" + commit[:9])
    with (dest / "runtime.tar").open("xb") as out:
        subprocess.run(["git", "archive", "--format=tar", commit, "agent_py_agent/__init__.py", "agent_py_agent/agent",
                        "agent_py_agent/config", "agent_py_agent/vendor", "pyproject.toml"],
                       cwd=TREE, stdout=out, check=True)
    with tarfile.open(dest / "runtime.tar", mode="r:") as archive:
        archive.extractall(dest, filter="data")
    return dest, commit


_OLD_LIFECYCLE = """
import sys
from contextlib import nullcontext
from pathlib import Path
from agent_py_agent.agent.subagents import coordination as cg
assert Path(cg.__file__).resolve().is_relative_to(Path.cwd())
ws, home = map(Path, sys.argv[1:3])
assert cg.creation_generation(ws, root_id='old')[1] and cg.creation_root_sidecars_exist(ws, 'old')
with cg.subagent_root_creation_guard(ws, 'old'):
    cg.note_creation_commit(ws)
assert cg.retire_subagent_creation_root(ws, 'old', verified_inactive=lambda: nullcontext(True))
assert not cg.creation_root_sidecars_exist(ws, 'old')
with cg.subagent_root_creation_guard(ws, 'old'):
    cg.note_creation_commit(ws)
assert cg.creation_root_sidecars_exist(ws, 'old')
if sys.argv[3].startswith('1c0e8c325'):
    from agent_py_agent.agent.user_space import core_state as core, owner_state as state
    assert Path(state.__file__).resolve().is_relative_to(Path.cwd())
    rev, rows, _ = state.read_snapshot(home, core.CURSOR)
    assert rows
    row = state.Row('["old-reader"]', 0, b'{}')
    n = state.write_rows(home, core.CURSOR, [row], expected_rev=rev, ready=True)
    assert n == rev + 1 and row in state.read_snapshot(home, core.CURSOR)[1]
"""


def test_old_release_ordinary_read_write_close_and_reopen(scope, old_tree):
    home, ws = scope
    _publish(ws, "old")
    r, _ = _source_paths(ws, "old")
    old_bytes = r.read_bytes(), r.with_suffix(".lock").read_bytes()
    tree, commit = old_tree
    assert _child(tree, _OLD_LIFECYCLE, ws, home, commit).returncode == 0
    assert cg.creation_root_sidecars_exist(ws, "old")
    assert (r.read_bytes(), r.with_suffix(".lock").read_bytes()) == old_bytes



def test_absent_roots_do_not_accumulate_phantom_rows(scope):
    home, ws = scope
    for ix in range(5):
        assert not cg.creation_root_sidecars_exist(ws, f"never-{ix}")
        assert cg.creation_generation(ws, root_id=f"never-{ix}")[1:] == (None, None)
    assert not any(ws.iterdir())
    with closing(sqlite3.connect((home / "owner_state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM fr_namespace WHERE domain='w_root_lock'").fetchone() == (0,)


def test_shared_workspace_only_advances_the_touched_root(scope):
    home, ws = scope
    for anchor in ("left", "right"):
        _publish(ws, anchor)
    before = _head(home, "right")
    shared = _head(home, "")
    _publish(ws, "left")
    assert _head(home, "right") == before
    assert _head(home, "")[1] > shared[1]
    _matches(home, ws, "left", "published")
    _matches(home, ws, "right", "published")


def test_reopened_guard_without_a_creator_stays_unattributed(scope):
    # The release does not carry a K0 creator binding. A changed lock identity
    # does not authorize adoption of metadata for the previous reservation.
    home, ws = scope
    _publish(ws, "reincarnate")
    first = _matches(home, ws, "reincarnate", "published")
    assert cg.retire_subagent_creation_root(ws, "reincarnate", verified_inactive=lambda: nullcontext(True))
    _publish(ws, "reincarnate")
    reused = _matches(home, ws, "reincarnate", "published")
    assert first["reservation"] != reused["reservation"]
    assert reused["creating_parent"] is None


def test_terminal_task_store_cannot_cancel_concurrent_live_child(scope):
    from agent_py_agent.agent.conversation.agent_activity import retire_terminal_creation_root
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.subagents.models import SubAgentTask
    from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex

    home, ws = scope
    anchor = "conversation-task"
    store = ConversationStore(ws.parent / "conversations", subagent_workspace=ws)
    thread = store.threads.create()
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": anchor, "goal": "synthetic"})
    index = SubagentRunIndex(ws)
    index.upsert(SubAgentTask(id="finished", root_id=anchor, goal="former", thought="", plan=[], status="DONE"))
    with ThreadPoolExecutor(max_workers=1) as pool, cg.subagent_root_creation_guard(ws, anchor):
        link = pool.submit(store.tasks.update_status, {"task_id": anchor, "status": "done"}).result(timeout=20)
        assert link.status == "done"
        index.upsert(SubAgentTask(id="late-record", root_id=anchor, goal="new", thought="", plan=[], status="RUNNING"))
    assert not retire_terminal_creation_root(ws, store.tasks, link)
    assert index.creation_root_has_live_references(anchor)
    _matches(home, ws, anchor, "published")


def test_other_root_changing_workspace_epoch_rejects_stale_observation(scope, monkeypatch):
    from agent_py_agent.agent.user_space.owner_state_rows import FileRows

    home, ws = scope
    old_cas = getattr(FileRows, "commit_observations", None)
    assert old_cas is not None, "missing source-verified CAS"
    paused, resume = Event(), Event()

    def delayed(repo, rows, **options):
        if any(r.key == _key("left") and json.loads(r.value)["state"] == "published" for r in rows) and not paused.is_set():
            paused.set()
            assert resume.wait(15)
        return old_cas(repo, rows, **options)

    monkeypatch.setattr(FileRows, "commit_observations", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        left = pool.submit(_publish, ws, "left")
        try:
            assert paused.wait(15)
            _publish(ws, "right")
        finally:
            resume.set()
        left.result(timeout=15)
    _matches(home, ws, "left", "published")
    _matches(home, ws, "right", "published")


def test_busy_k0_does_not_hold_the_authoritative_file_writer(scope):
    home, ws = scope
    with closing(sqlite3.connect(home / "owner_state.sqlite3")) as db, ThreadPoolExecutor(max_workers=1) as pool:
        db.execute("BEGIN IMMEDIATE")
        future = pool.submit(_publish, ws, "busy")
        try:
            future.result(timeout=4)
            assert _head(home, "busy")[1] == 0
        finally:
            db.rollback()
    assert cg.creation_root_sidecars_exist(ws, "busy")
    _matches(home, ws, "busy", "published")


def test_unpublished_candidate_is_not_attributed_to_a_later_file_only_publisher(scope, monkeypatch):
    from agent_py_agent.agent.subagents.manager import SubAgentManager

    home, ws = scope
    manager = SubAgentManager(ws, owner_home_dir=str(home))
    original = manager.create_run(goal="Synthetic parent")
    with monkeypatch.context() as patch:
        def fail_before_authority(*args, **kwargs):
            raise OSError("synthetic write interruption")
        patch.setattr(manager.base_service, "_materialize_agent_thread", fail_before_authority)
        with manager.root_creation_guard(original.id), pytest.raises(OSError, match="synthetic"):
            manager.create_run(goal="Will not publish", parent_id=original.id, root_id=original.id)
    _publish(ws, original.id)
    row = _matches(home, ws, original.id, "published")
    assert row["creating_parent"] is None and row["creator_run"] is None


_DIE_AFTER_CLOSE = """
import os, sys
from pathlib import Path
from contextlib import nullcontext
from agent_py_agent.agent.subagents import coordination as cg
assert Path(cg.__file__).resolve().is_relative_to(Path.cwd())
ws = Path(sys.argv[1])
original = cg.unlink_file_beneath
def unlink(root, parts):
    result = original(root, parts)
    if parts[-1].endswith('.lock'):
        os._exit(88)
    return result
cg.unlink_file_beneath = unlink
cg.retire_subagent_creation_root(ws, 'closing', verified_inactive=lambda: nullcontext(True))
"""


def test_interrupted_close_repairs_existing_row_without_recreating_the_guard(scope):
    home, ws = scope
    _publish(ws, "closing")
    original = _head(home, "closing")
    assert original[1] > 0
    assert _child(TREE, _DIE_AFTER_CLOSE, ws).returncode == 88
    assert not cg.creation_root_sidecars_exist(ws, "closing")
    closed = _matches(home, ws, "closing", "closed")
    assert closed["reservation"] == original[2]["reservation"]
    unchanged = _head(home, "closing")
    assert not cg.creation_root_sidecars_exist(ws, "closing")
    assert _head(home, "closing") == unchanged
