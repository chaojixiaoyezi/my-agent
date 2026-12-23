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


def _tick(owner, cursor=None, *, commit=None, configured=None):
    request = StorageLaneRequest(
        kind="thread_index",
        home=SimpleNamespace(owner_home_dir=owner, owner_workspace_dir=owner / "workspace"),
        now=0, cursor=cursor or {}, budget=StorageLaneBudget(128, None, None),
        legal_hold=False, include_global_indexes=False, pressure=None, commit=commit,
        config=SimpleNamespace(conversation_workspace=configured),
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



@pytest.mark.parametrize("escaped", ["sibling", "parent_component"])
def test_outside_configured_root_advances_local_discovery_and_retries_corrected_config(tmp_path, escaped):
    owner = tmp_path / "owner"
    outside = tmp_path / "outside"
    local = owner / "workspace/runtime/workspaces/alpha/conversations"
    outside_threads = ConversationStorage(outside, initialize=False).threads_dir
    outside_threads.mkdir(parents=True)
    marker = outside_threads / "foreign.json"
    marker.write_text("foreign owner")
    local_threads = ConversationStorage(local, initialize=False).threads_dir
    local_threads.mkdir(parents=True)
    configured = outside if escaped == "sibling" else owner / ".." / outside.name

    first = _tick(owner, configured=configured)
    second = _tick(owner, first["cursor"], configured=configured)
    error, = second["errors"]
    assert error["code"] == "THREAD_INDEX_CONFIG_SCOPE_MISMATCH"
    assert error["side_effects"] == "not_started"
    assert "conversation_workspace" in error["next_action"]
    assert second["cursor"]["configured_done"]
    assert second["cursor"]["scopes"]
    assert (local / ".threads-thread-list.sqlite3").is_file()
    assert list(outside.iterdir()) == [outside_threads]
    assert marker.read_text() == "foreign owner"

    done = _tick(owner, second["cursor"], configured=configured)
    assert done["complete"] and done["cursor"] == {}
    assert not done.get("errors")

    corrected = owner / "corrected/conversations"
    ConversationStorage(corrected, initialize=False).threads_dir.mkdir(parents=True)
    first = _tick(owner, done["cursor"], configured=corrected)
    corrected_slice = _tick(owner, first["cursor"], configured=corrected)
    assert not corrected_slice.get("errors")
    assert (corrected / ".threads-thread-list.sqlite3").is_file()


def test_transient_configured_root_probe_keeps_cursor_and_canonical_data(tmp_path, monkeypatch):
    from agent.common import nofollow_fs

    configured = tmp_path / "configured/conversations"
    threads = ConversationStorage(configured, initialize=False).threads_dir
    threads.mkdir(parents=True)
    canonical = threads / "thread-kept.json"
    canonical.write_text(json.dumps(ConversationThread(
        canonical_user_id="test", thread_id="thread-kept",
    ).to_dict()))
    original = canonical.read_bytes()
    first = _tick(tmp_path, configured=configured)
    open_directory = nofollow_fs.open_directory_beneath

    def fail_once(owner, parts, **kwargs):
        if parts == ("configured", "conversations"):
            raise OSError(errno.EIO, "directory probe temporarily unavailable")
        return open_directory(owner, parts, **kwargs)

    with monkeypatch.context() as failed_probe:
        failed_probe.setattr(nofollow_fs, "open_directory_beneath", fail_once)
        failed = _tick(tmp_path, first["cursor"], configured=configured)
    assert failed["cursor"] == {"direct_done": True, "configured_done": True, "root": str(configured.relative_to(tmp_path))}
    assert failed["errors"][0]["code"] == "THREAD_INDEX_MAINTENANCE_DEFERRED"
    assert failed["errors"][0]["side_effects"] == "not_started"
    assert canonical.read_bytes() == original
    assert not (configured / ".threads-thread-list.sqlite3").exists()

    recovered = _tick(tmp_path, failed["cursor"], configured=configured)
    assert "root" not in recovered["cursor"] and not recovered.get("errors")
    assert (configured / ".threads-thread-list.sqlite3").is_file()
    assert canonical.read_bytes() == original


def test_global_index_keeps_healthy_tail_after_error_limit_and_oversize(tmp_path):
    from agent_py_agent.agent.user_space.home_index_rebuild import reconcile_home_index_page
    from agent_py_agent.tests.test_f155_w8_index_convergence import setup_workspace

    home, root = setup_workspace(tmp_path)
    path = home.global_index_active_tasks_jsonl
    path.parent.mkdir(parents=True)
    outside = tmp_path / "foreign-owner"
    outside.mkdir()
    outside_row = json.dumps({"owner_id": home.owner_id, "task_id": "task", "task_path": str(outside)})
    prefix = b"{broken json}\n" * 20 + (outside_row.encode() + b"\n") * 20
    healthy = json.dumps({
        "owner_id": home.owner_id, "task_id": "task", "task_path": str(root), "status": "active",
    }).encode() + b"\n"
    oversize = json.dumps({"owner_id": home.owner_id, "title": "x" * 15_000}).encode() + b"\n"
    path.write_bytes(prefix + oversize + healthy)
    original = path.read_bytes()
    cursor, repaired = "", 0
    for turn in range(16):
        report = reconcile_home_index_page(
            home, owner_id=home.owner_id, cursor=cursor, budget=StorageLaneBudget(128, 8192, None),
        )
        assert report["bytes"] <= 8192
        if turn == 0:
            assert len(report["errors"]) == 16
            assert json.loads(report["next_cursor"])["offset"] >= len(prefix)
        repaired += report["repaired"]
        cursor = report["next_cursor"]
        if not cursor:
            break
    assert not cursor and repaired == 1
    assert path.read_bytes() == original
    assert list(outside.iterdir()) == []


def test_thread_cache_threshold_is_independent_of_projection_record_limit(tmp_path):
    from agent.conversation.store_threads import _THREAD_RECORD_CACHE, ThreadStore
    from agent.conversation.thread_read_index import ThreadReadIndex

    storage = ConversationStorage(tmp_path / "conversations", initialize=False)
    storage.threads_dir.mkdir(parents=True)
    before = _THREAD_RECORD_CACHE.stats()["oversize_rejects"]
    index = ThreadReadIndex(ThreadStore(storage))
    for label, padding in (("medium", 65_536), ("large", 1_048_576)):
        thread = ConversationThread(
            canonical_user_id="test", thread_id=f"thread-{label}", metadata={"text": "x" * padding},
        )
        path = storage.thread_path(thread.thread_id)
        path.write_text(json.dumps(thread.to_dict()))
        row, error = index._read(path)
        if label == "medium":
            assert error is None and row["thread_id"] == thread.thread_id
            assert str(path) not in _THREAD_RECORD_CACHE
        else:
            assert not row and error["error_code"] == "THREAD_INDEX_RECORD_TOO_LARGE"
    assert _THREAD_RECORD_CACHE.stats()["oversize_rejects"] == before + 1
