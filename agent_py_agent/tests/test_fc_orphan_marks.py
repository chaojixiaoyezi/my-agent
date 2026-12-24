"""The marks "this owner may have open runs": one row while somebody has work, no write per question."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import families_for_scope
from agent_py_agent.tests.kept_helpers import kept_json, put_kept


@pytest.fixture(params=["local/main", "providers/feishu/users/u1"], ids=["terminal", "feishu"])
def place(tmp_path, request, monkeypatch):
    home = (tmp_path / "agent-home").resolve()
    paths = gateway_paths_from_root(home / "owners/local/main/workspace/runtime/services/gateway")
    paths.processing.mkdir(parents=True)
    changes = activity.OrphanChanges()
    monkeypatch.setattr(activity, "orphan_changes", changes)
    monkeypatch.setattr("agent_py_agent.agent.gateway_parts.request_binding.orphan_changes", changes)
    activity.register_gateway_root_for_home(home, paths.root)
    with kept_files.transaction(paths.root, scope="gateway"):
        pass
    owner = home / "owners" / request.param
    owner.mkdir(parents=True, exist_ok=True)
    return changes, paths, home, owner, request.param


def _commits(paths):
    with kept_files.read_connection(paths.root) as conn:
        row = conn.execute("SELECT seq FROM gw_orphan_meta WHERE id=1").fetchone()
        rows = [tuple(item) for item in conn.execute("SELECT owner_ref, seq FROM gw_orphan_changes ORDER BY seq")]
    return (row[0] if row else 0), rows


def test_a_marked_owner_writes_nothing_more_until_the_reader_lets_go(place):
    changes, paths, home, owner, ref = place
    changes.follow(home)
    changes.note(owner)
    assert _commits(paths) == (1, [(ref, 1)])
    for _ in range(5):
        changes.note(owner)
    assert _commits(paths) == (1, [(ref, 1)])
    end, seen, lost = changes.read(0)
    assert (end, len(seen), lost) == (6, 6, False)

    # Somebody starts work after the reader's last look: the mark stays.
    changes.note(owner)
    assert changes.release(home, {ref}, end) == set()
    end, _, _ = changes.read(end)
    assert changes.release(home, {ref}, end) == {ref}
    # From here a new run writes its mark again, even before the row is gone.
    changes.note(owner)
    assert _commits(paths) == (2, [(ref, 2)])
    reader = activity.OrphanJournalReader(home, gateway_root=paths.root)
    reader.clear([(ref, 1)])
    assert _commits(paths) == (2, [(ref, 2)])
    reader.clear([(ref, 2)])
    assert _commits(paths) == (2, [])


def test_without_a_reader_in_this_process_every_change_is_on_disk(place):
    changes, paths, home, owner, ref = place
    for count in (1, 2, 3):
        changes.note(owner)
        assert _commits(paths) == (count, [(ref, count)])
    changes.follow(home)
    changes.note(owner)
    changes.unfollow(home)
    changes.note(owner)
    assert _commits(paths) == (5, [(ref, 5)])


def test_a_lost_ring_entry_gives_back_every_marked_owner(place):
    changes, paths, home, owner, ref = place
    changes.capacity = 2
    changes.follow(home)
    changes.note(owner)
    cursor, _, _ = changes.read(0)
    for _ in range(4):
        changes.note(owner)
    assert changes.release(home, {ref}, cursor) == set()
    _, _, lost = changes.read(cursor)
    assert lost and changes.marked(home) == ((home, ref),)


def _request(paths, owner):
    path = paths.processing / "ask.json"
    put_kept(path, {"id": "ask", "status": "processing", "turn_phase": "open", "execution_attempt_id": "try-1",
                    "lease_epoch": 1})
    live = kept_json(path)
    binding = {"invocation_run_id": "ask", "task_id": "task", "run_id": "run", "agent_run_id": "agent-run",
               "attempt_id": "attempt"}
    return path, live, GatewayTaskBindingWriter(path, "ask", live, "try-1"), binding


def test_the_mark_of_a_new_run_travels_with_the_execution_binding(place, monkeypatch):
    changes, paths, home, owner, ref = place
    path, live, writer, binding = _request(paths, owner)
    for family in families_for_scope("gateway"):
        kept_files._ensure_family_active(paths.root, family)  # the one-time look for older files is not part of a question
    commits = []
    real = kept_files._begin_write
    monkeypatch.setattr(kept_files, "_begin_write", lambda *args, **options: commits.append(1) or real(*args, **options))
    changes.follow(home)
    with changes.in_hand():
        changes.note(owner)
        assert not commits
        assert writer.bind_runtime_authority(binding) is True
        assert len(commits) == 1
    assert len(commits) == 1 and kept_json(path)["runtime_authority"]["attempt_id"] == "attempt"
    assert _commits(paths) == (1, [(ref, 1)]) and changes.marked(home) == ((home, ref),)
    assert changes.read(0)[1] == ((home, ref),)


def test_a_binding_that_fails_leaves_the_mark_on_its_own(place, monkeypatch):
    changes, paths, home, owner, ref = place
    path, live, writer, binding = _request(paths, owner)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("synthetic: disk is full")

    with pytest.raises(sqlite3.OperationalError), changes.in_hand():
        changes.note(owner)
        with monkeypatch.context() as patch:
            patch.setattr("agent_py_agent.agent.gateway_parts.request_binding.update_json_file_atomic", broken)
            writer.bind_runtime_authority(binding)
    assert "runtime_authority" not in kept_json(path)
    assert _commits(paths) == (1, [(ref, 1)])
    assert changes.read(0)[1] == ((home, ref),)
