"""Run settlement must have one *current* conversation store. Read-side review only."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id


@pytest.fixture(params=("tui", "feishu"))
def owner(tmp_path, request):
    identity = OwnerIdentity.local_main() if request.param == "tui" else OwnerIdentity.provider_user("feishu", "reviewer")
    return resolve_owner_home(tmp_path, identity)


def _store(owner, name, *, top=False):
    project = owner.root / "projects" / name
    project.mkdir(parents=True, exist_ok=True)
    root = owner.home_dir / "conversations" if top else (
        owner.workspace_dir / "runtime" / "workspaces" / _workspace_scope_id(project) / "conversations"
    )
    store = ConversationStore(root)
    identity = owner.identity
    thread = store.threads.get_or_create({
        "channel": "tui" if identity.provider == "local" else "feishu",
        "channel_conversation_id": name, "channel_user_id": identity.owner_id, "canonical_user_id": identity.owner_id,
        "owner_id": owner.owner_id, "owner_home": str(owner.home_dir), "workspace_root": str(project),
        "cwd": str(project),
    })
    assert (thread.owner_id, thread.owner_home, thread.workspace_root) == (
        owner.owner_id, str(owner.home_dir), str(project),
    )
    return store, thread


def _link(store_thread, task_id, status="active"):
    store, thread = store_thread
    link = store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "Example", "status": status})
    assert (link.task_id, link.thread_id, link.status, link.pack_origin) == (task_id, thread.thread_id, status, "")
    return link


def _record(owner, store_thread):
    """What a run made by this store's agent records (run_workspace.RUN_TASK_LINK_STORE_KEY), as the writer writes it."""
    return store_thread[0].storage.root.relative_to(owner.home_dir).as_posix()


def _store_for(owner, record):
    root, reason = maintenance._run_link_store(owner.home_dir, record)
    return (None if root is None else ConversationStore(root, initialize=False)), reason


# Ported by SA-9 (12-18 07:xx) to the locator the lead accepted from review 559: the run records the store its link is
# in when it is made, and settlement reads that store only. _RunTaskLinks and its scope probe are gone; each case keeps
# its scenario and now asserts the recorded store decides, never a search.
def test_two_established_workspace_stores_are_ambiguous(owner):
    first, second = _store(owner, "first"), _store(owner, "second")
    _link(first, "shared", status="completed")
    _link(second, "shared")
    _link(first, "unique")
    for made_in, status in ((first, "completed"), (second, "active")):
        store, reason = _store_for(owner, _record(owner, made_in))
        assert reason == "" and store.storage.root == made_in[0].storage.root
        assert store.tasks.load("shared").status == status
    store, reason = _store_for(owner, _record(owner, second))
    assert store.tasks.load("unique") is None  # the other store's link is never read
    assert _store_for(owner, None) == (None, "task_link_store_unnamed")


def test_top_and_workspace_records_are_not_a_unique_match(owner):
    """Review 559 P1 (a): an owner-level link with the same task id must not shadow the store the run names."""
    root, workspace = _store(owner, "former", top=True), _store(owner, "current")
    assert root[0].storage.root != workspace[0].storage.root
    _link(root, "shared", status="completed")
    _link(workspace, "shared")
    store, reason = _store_for(owner, _record(owner, workspace))
    assert reason == "" and store.storage.root == workspace[0].storage.root
    assert maintenance._run_task_unsettled(store, "shared", 0) == "task_open"
    top, reason = _store_for(owner, _record(owner, root))
    assert reason == "" and top.storage.root == root[0].storage.root


def test_new_workspace_on_an_open_page_invalidates_its_previous_inventory(owner):
    """Review 559 P1 (b): no inventory is kept; a store opened between two lookups is read when a run names it."""
    first = _store(owner, "first")
    _link(first, "first-on-page")
    _link(first, "shared", status="completed")
    store, reason = _store_for(owner, _record(owner, first))
    assert reason == "" and store.tasks.load("first-on-page") is not None
    # A second normal project is opened under this same owner between the page's two lookups.
    second = _store(owner, "second")
    _link(second, "shared")
    selected, reason = _store_for(owner, _record(owner, second))
    assert reason == "" and selected.storage.root == second[0].storage.root
    assert selected.tasks.load("shared").status == "active"


def test_open_or_resumable_link_is_not_eligible_and_recent_terminal_link_waits(owner):
    first = _store(owner, "first")
    for status in ("active", "interrupted", "blocked", "completed"):
        _link(first, status, status=status)
    store, reason = _store_for(owner, _record(owner, first))
    assert reason == "" and store.storage.root == first[0].storage.root
    for task in ("active", "interrupted", "blocked", "completed"):
        # Nothing was aged, and the closed record cannot pass the grace cutoff.
        assert maintenance._run_task_unsettled(store, task, 0) == (
            "recent_or_changed" if task == "completed" else "task_open"
        )


def test_scope_and_probe_bounds_do_not_turn_a_partial_search_into_a_match(owner):
    """No search and no bound: among 137 scopes the named store is the only one used. A run that names no store, or a
    record that is not a relative path inside the owner home, is kept with its own counted reason."""
    first = _store(owner, "first")
    _link(first, "only")
    scopes = first[0].storage.root.parent.parent
    for n in range(1, 137):
        (scopes / _workspace_scope_id(owner.root / "projects" / f"batch{n}")).mkdir()
    store, reason = _store_for(owner, _record(owner, first))
    assert reason == "" and store.tasks.load("only") is not None
    assert _store_for(owner, None) == (None, "task_link_store_unnamed")
    outside = f"../{owner.home_dir.name}/{_record(owner, first)}"
    for record in (str(first[0].storage.root), outside, "", ".", 7):
        assert _store_for(owner, record) == (None, "task_link_store_invalid")


def _loose_old_data(owner):
    work = owner.runs_dir / "2026-01-02" / "example" / "work"
    work.mkdir(parents=True)
    (work / "state.json").write_text(json.dumps({"task_id": "example", "status": "RUNNING"}), encoding="utf-8")
    (work / "run_workspace.json").write_text(json.dumps({
        "task_id": "example", "owner_id": owner.owner_id, "owner_home": str(owner.home_dir),
    }), encoding="utf-8")
    return work


def _originals(work):
    return {p.name: (p.stat().st_mtime_ns, p.stat().st_mode, p.read_bytes()) for p in work.iterdir()}


def test_current_reader_needs_no_writer_sidecar_for_an_old_run(owner):
    from agent_py_agent.agent.user_space.home_runtime_query import (
        TaskWorkspaceQuery,
        list_task_workspaces,
    )

    work = _loose_old_data(owner)
    before = _originals(work)
    paths = home_paths_with_owner(home_paths(owner.root), owner)
    [row] = list_task_workspaces(paths, TaskWorkspaceQuery(date_key="2026-01-02"))
    assert row["state"]["status"] == "RUNNING" and row["root"] == str(work.parent)
    assert not row["state_load_error"] and not row["workspace_load_error"]
    assert _originals(work) == before and not list(work.glob("*.lock"))


def test_current_writer_creates_its_ordinary_sidecar(tmp_path):
    from agent_py_agent.agent.common import json_io

    path = tmp_path / "document.json"
    lock = path.with_suffix(".json.lock")
    assert not lock.exists()
    with json_io.locked_json_path(path):
        inode = lock.stat().st_ino
        path.write_text("{}", encoding="utf-8")
    with json_io.locked_json_path(path):
        assert lock.stat().st_ino == inode and json_io.read_json_object(path) == {}


# Git blob IDs of the actual reader, layout, owner resolver and JSON I/O entry points in the named releases.
_OLD_BLOBS = {
    "MY_AGENT_RELEASE_1208_EXPORT": ("6e38235dea3a16a07e4d3225b46bc82accbc168b",
                                     "2d1a334456af72bbeed205459e45e351745ed710",
                                     "80b5de39f257dd779fce96126c0c6216e233e7e9",
                                     "81f5e5c0d8c6b1c2a565b25ad08a21a39af99912"),
    "MY_AGENT_B2_LEGACY_EXPORT": ("6e38235dea3a16a07e4d3225b46bc82accbc168b",
                                  "ca78048ea34ffe4800538445f5c36319a481b199",
                                  "0e7ad65aabf4b9bea4564aeec7df18572d7a6cbd",
                                  "2236660c77ed72bf243666f805377cf078d19c92"),
}


def _check_reader(source, name):
    paths = ("user_space/home_runtime_query.py", "user_space/home_layout.py", "user_space/owner_resolver.py",
             "common/json_io.py")
    for path, expected in zip(paths, _OLD_BLOBS[name], strict=True):
        raw = (Path(source) / "agent_py_agent" / "agent" / path).read_bytes()
        assert hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() == expected


_OLD_READER = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.user_space import home_runtime_query as query
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner, owner_identity_from_owner_id, resolve_owner_home

source, home, owner_id, lock_root = sys.argv[1:]
for module in (query, json_io):
    assert Path(module.__file__).resolve().is_relative_to(Path(source).resolve())
owner = resolve_owner_home(home, owner_identity_from_owner_id(owner_id))
paths = home_paths_with_owner(home_paths(home), owner)
[row] = query.list_task_workspaces(paths, query.TaskWorkspaceQuery(date_key="2026-01-02"))
# A different, plain document: get its normal writer lock twice. No sidecar is ever removed.
path = Path(lock_root) / "document.json"
sidecar = path.with_name(path.name + ".lock")
assert not sidecar.exists()
with json_io.locked_json_path(path):
    inode = sidecar.stat().st_ino
    path.write_text("{}", encoding="utf-8")
with json_io.locked_json_path(path):
    assert sidecar.stat().st_ino == inode and json_io.read_json_object(path) == {}
disabled = sys.dont_write_bytecode
print(json.dumps([row["state"]["task_id"], row["state"]["status"], row["root"], row["state_load_error"],
                  row["workspace_load_error"], disabled]))
"""


@pytest.mark.parametrize("source_env", ("MY_AGENT_RELEASE_1208_EXPORT", "MY_AGENT_B2_LEGACY_EXPORT"))
def test_original_reader_on_untouched_old_files_and_normal_writer_lock_creation(owner, source_env):
    source = os.environ.get(source_env)
    if not source:
        pytest.skip(f"{source_env} is required to run the original release reader")
    _check_reader(source, source_env)
    work = _loose_old_data(owner)
    before = _originals(work)
    plain = owner.root / "plain"
    plain.mkdir()
    env = dict(os.environ, PYTHONPATH=source, PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.run(
        [sys.executable, "-B", "-X", "gil=0", "-c", _OLD_READER, source, str(owner.root), owner.owner_id, str(plain)],
        cwd=plain, env=env, capture_output=True, text=True, timeout=90, check=True,
    )
    assert json.loads(child.stdout) == ["example", "RUNNING", str(work.parent), {}, {}, True]
    assert _originals(work) == before and not list(work.glob("*.lock"))
