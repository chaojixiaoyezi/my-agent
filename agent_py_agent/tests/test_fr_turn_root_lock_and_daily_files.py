"""Ordinary parent closeout and creation-root readers; no server or dispatched child."""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts.request_binding import gateway_runtime_authority
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.tests._old_release_trees import OLD_GUARD_READER, child
from agent_py_agent.tests._old_release_trees import old_trees as old_trees
from agent_py_agent.tests.test_turn_transition_lock_retire import _agent, _finish, _prepare


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_ten_settled_childless_turns_do_not_materialize_creation_roots(tmp_path, channel):
    agent = _agent(tmp_path, channel)
    seen = []
    for n in range(10):
        paths, processing, row = _prepare(agent, channel, n)
        root = gateway_runtime_authority(row, row["id"])["task_id"]
        seen.append(coordination._root_guard_path(agent.subagents.workspace, root))
        _finish(agent, paths, processing, row)
        receipt = json.loads((paths.terminal / processing.name).read_bytes())
        proof = receipt["capability_closeout"]
        assert proof["parent_task_id"] == root and proof["acknowledged"] is True
        assert proof["selection_boundary"]["children"] == {}
    assert len(set(seen)) == 10
    # Non-POSIX keeps its ordinary file-authoritative root guard; don't assume a shared
    # workspace flock exists there. No platform may invent a published generation.
    assert all(not stamp.exists() for stamp in seen)
    expected_locks = 0 if json_io.fcntl is not None else len(seen)
    assert sum(stamp.with_suffix(".lock").is_file() for stamp in seen) == expected_locks


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_preexisting_reservation_remains_the_same_after_the_turn(tmp_path, channel):
    agent = _agent(tmp_path, channel)
    paths, processing, row = _prepare(agent, channel, 1)
    root = gateway_runtime_authority(row, row["id"])["task_id"]
    stamp = coordination._root_guard_path(agent.subagents.workspace, root)
    # An ordinary prepare without a publish is still an actual legacy reservation.
    with agent.subagents.root_creation_guard(root):
        assert coordination.active_creation_root(agent.subagents.workspace) == root
    lock = stamp.with_suffix(".lock")
    before = lock.stat()
    _finish(agent, paths, processing, row)
    after = lock.stat()
    assert not stamp.exists()
    assert (before.st_dev, before.st_ino, before.st_ctime_ns, before.st_mtime_ns) == (
        after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns)


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_active_workspace_uses_its_ordinary_root_and_leaves_the_subtask(tmp_path, channel):
    agent = _agent(tmp_path, channel)
    manager = agent.subagents
    parent = manager.create_run(goal="Synthetic parent")
    child = manager.create_run(goal="Synthetic subtask", parent_id=parent.id, root_id=parent.id, depth=1)
    paths, processing, row = _prepare(agent, channel, 1)
    root = gateway_runtime_authority(row, row["id"])["task_id"]
    stamp = coordination._root_guard_path(manager.workspace, root)
    assert not stamp.with_suffix(".lock").exists()
    _finish(agent, paths, processing, row)
    assert stamp.with_suffix(".lock").is_file()
    assert not stamp.exists()
    assert manager.load(child.id).status == child.status


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_child_committed_after_an_earlier_observation_is_still_published_and_readable(tmp_path, channel):
    agent = _agent(tmp_path, channel)
    paths, processing, row = _prepare(agent, channel, 1)
    root = gateway_runtime_authority(row, row["id"])["task_id"]
    manager = agent.subagents
    observe = getattr(manager, "parent_closeout_root_guard", manager.root_creation_guard)
    # Two ordinary transactions, in order: the earlier observation is not an authorization to retire.
    with observe(root):
        assert not coordination._root_guard_path(manager.workspace, root).exists()
    # The gateway creator already holds the original per-root guard when it publishes the child.
    with manager.root_creation_guard(root):
        child = manager.create_run(goal="Synthetic later subtask", parent_id=root, root_id=root, depth=1)
    stamp = coordination._root_guard_path(manager.workspace, root)
    before = [(p.stat().st_ino, p.read_bytes()) for p in (stamp, stamp.with_suffix(".lock"))]
    _finish(agent, paths, processing, row)
    assert manager.load(child.id).parent_id == root
    assert [(p.stat().st_ino, p.read_bytes()) for p in (stamp, stamp.with_suffix(".lock"))] == before


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_original_already_held_root_remains_the_guard_for_nested_closeout(tmp_path, channel):
    manager = _agent(tmp_path, channel).subagents
    root = "ordinary-open-root"
    guard = getattr(manager, "parent_closeout_root_guard", manager.root_creation_guard)
    with manager.root_creation_guard(root):
        with guard(root):
            assert coordination.active_creation_root(manager.workspace) == root
            assert not coordination.creation_guard_held(manager.workspace)


@pytest.mark.parametrize("channel", ("tui", "feishu"))
def test_both_previous_readers_see_the_result_of_empty_and_reserved_closeouts(tmp_path, channel, old_trees):
    agent = _agent(tmp_path, channel)
    manager = agent.subagents
    expected = []
    for n in (1, 2):
        paths, processing, row = _prepare(agent, channel, n)
        root = gateway_runtime_authority(row, row["id"])["task_id"]
        path = coordination._root_guard_path(manager.workspace, root)
        if n == 2:
            with manager.root_creation_guard(root):
                pass  # Preserve a real preexisting reservation.
        _finish(agent, paths, processing, row)
        assert not path.exists()
        generation = coordination.creation_generation(manager.workspace, root_id=root)
        lock = coordination._guard_stamp(path.with_suffix(".lock"))
        expected.append((root, generation[1], generation[2], lock[0] if lock is not None else None))
    for tree in old_trees:
        assert child(tree, OLD_GUARD_READER, manager.workspace, json.dumps(expected)) == len(expected)
