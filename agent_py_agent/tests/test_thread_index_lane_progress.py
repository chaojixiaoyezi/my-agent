"""线程索引通道按根隔离确定性拒绝，保留瞬时错误的原位重试。"""
import errno
import json
from types import SimpleNamespace

import pytest
from agent.conversation.models import ConversationThread
from agent.conversation.store_layout import ConversationStorage
from agent.conversation.thread_read_index import maintain_thread_index_lane
from agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)


def _tick(owner, cursor=None, *, commit=None):
    request = StorageLaneRequest(
        kind="thread_index",
        home=SimpleNamespace(owner_home_dir=owner, owner_workspace_dir=owner / "workspace"),
        now=0, cursor=cursor or {}, budget=StorageLaneBudget(128, None, None),
        legal_hold=False, include_global_indexes=False, pressure=None, commit=commit,
    )
    return validate_lane_receipt(maintain_thread_index_lane(request))


def _refuse_first_root(owner, placement):
    target = owner / "untouched"
    target.mkdir()
    root = owner / "conversations"
    if placement == "projection_lock":
        (root / "threads").mkdir(parents=True)
        lock_target = target / "untouched.lock"
        lock_target.touch()
        (root / ".threads-thread-list.sqlite3.lock").symlink_to(lock_target)
    else:
        root.symlink_to(target, target_is_directory=True)
    return target


@pytest.mark.parametrize("placement", ["root", "projection_lock"])
def test_refused_root_is_skipped_and_workspace_root_progresses(tmp_path, placement):
    target = _refuse_first_root(tmp_path, placement)
    root = tmp_path / "workspace/runtime/workspaces/alpha/conversations"
    storage = ConversationStorage(root, initialize=False)
    storage.threads_dir.mkdir(parents=True)
    thread = ConversationThread(canonical_user_id="test", thread_id="thread-legacy")
    canonical = storage.thread_path(thread.thread_id)
    canonical.write_text(json.dumps(thread.to_dict()))
    original = canonical.read_bytes()

    original_target = {path.name: path.stat() for path in target.iterdir()}

    first = _tick(tmp_path)
    assert first["cursor"] == {"direct_done": True}
    assert not first["complete"]
    error, = first["errors"]
    assert error["code"] == "THREAD_INDEX_MAINTENANCE_DEFERRED"
    assert error["disposition"] == "root_skipped"
    assert error["root"] == "conversations"
    assert error["error_type"] == "NoFollowPathError"
    assert error["side_effects"] == "projection_only"
    assert error["message"] and "符号链接" in error["next_action"]

    second = _tick(tmp_path, first["cursor"])
    assert not second.get("errors")
    assert second["items"] >= 2
    assert "root" not in second["cursor"]
    assert (root / ".threads-thread-list.sqlite3").is_file()
    assert canonical.read_bytes() == original
    assert {path.name: path.stat() for path in target.iterdir()} == original_target
    assert _tick(tmp_path, second["cursor"])["complete"]


def test_transient_io_error_pins_the_root_for_the_next_slice(tmp_path):
    (tmp_path / "conversations" / "threads").mkdir(parents=True)

    def busy(_operation):
        raise OSError(errno.EBUSY, "projection busy")

    first = _tick(tmp_path, commit=busy)
    assert first["cursor"] == {"direct_done": True, "root": "conversations"}
    assert not first["complete"]
    error, = first["errors"]
    assert error["code"] == "THREAD_INDEX_MAINTENANCE_DEFERRED"
    assert error["error_type"] == "OSError"
    assert "disposition" not in error and "root" not in error

    second = _tick(tmp_path, first["cursor"])
    assert not second.get("errors")
    assert second["cursor"] == {"direct_done": True}
    assert (tmp_path / "conversations/.threads-thread-list.sqlite3").is_file()


def test_a_refused_root_is_only_retried_on_the_next_full_pass(tmp_path):
    workspace = tmp_path / "workspace/runtime/workspaces/alpha"
    workspace.mkdir(parents=True)
    _refuse_first_root(workspace, "projection_lock")
    cursor = {}
    for _ in range(2):
        direct = _tick(tmp_path, cursor)
        assert direct["cursor"] == {"direct_done": True}
        refused = _tick(tmp_path, direct["cursor"])
        error, = refused["errors"]
        assert error["disposition"] == "root_skipped"
        assert error["root"] == "workspace/runtime/workspaces/alpha/conversations"
        assert refused["cursor"]["scopes"]
        assert "root" not in refused["cursor"]
        settled = _tick(tmp_path, refused["cursor"])
        assert settled["complete"]
        assert not settled.get("errors")
        assert settled["cursor"] == {}
        cursor = settled["cursor"]
