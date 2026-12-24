"""普通同一用户的任务保全、会话写入与分页。只使用临时合成数据。"""
from agent_py_agent.agent.conversation.session_task_retention import (
    maintain_session_task_payloads_lane,
)
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_bytes
from agent_py_agent.tests.test_issues_w8_session_task_payloads import _fixture, _request


def test_kept_retention_waits_at_original_cursor_for_reference_index(tmp_path, monkeypatch):
    home, conversation, task, _, now = _fixture(tmp_path, sender="")
    path = conversation.session_tasks._path(task.task_id)
    assert kept_files.active_ref(path) is not None
    before = kept_bytes(path)
    pins = retention_scan._RetentionPins(home.owner_home_dir, complete=False)
    monkeypatch.setattr(retention_scan, "current_retention_pins", lambda *a, **kw: (pins, False))
    result = maintain_session_task_payloads_lane(_request(home, now))
    assert result["deferred_reason"] == "pins_incomplete"
    assert result["cursor"]["directory"] == {}
    assert result["skipped"] == {"pins_incomplete": 1}
    assert kept_bytes(path) == before


def test_claim_small_directory_probe_reads_same_number_in_20_and_2000(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.claim_activity_projection import _small_proof

    monkeypatch.setattr(kept_files, "change_token", lambda directory: 1)
    reads = []
    for total in (20, 2000):
        def listing(directory, pattern, *, limit=None, page_size=None):
            length = total if limit is None else min(total, limit)
            reads.append(length)
            return tuple(f"claim-{index:04}.json" for index in range(length))

        monkeypatch.setattr(kept_files, "listing", listing)
        assert _small_proof(tmp_path) == (None, 17, None)
    assert reads == [17, 17]


def test_activity_is_stored_once_before_return_and_also_during_active_turn(tmp_path):
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.conversation.store_threads import (
        enter_thread_turn_lane,
        exit_thread_turn_lane,
    )
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.tests.kept_helpers import kept_json

    home = home_paths(tmp_path)
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.create(owner_id="local/main", title="同一会话")
    path = store.storage.thread_path(thread.thread_id)
    enter_thread_turn_lane(store, thread.thread_id)
    try:
        updated = store.threads.record_user_activity(thread.thread_id, request_id="request-one")
        fields = kept_json(path)["metadata"]
        assert fields["last_user_activity_request_id"] == "request-one"
        assert fields["last_user_activity_at"] == updated.metadata["last_user_activity_at"]
        assert fields["user_activity_generation"] == 1
        revision = kept_files.stat_file(path).revision
        store.threads.record_user_activity(thread.thread_id, request_id="request-one")
        assert kept_files.stat_file(path).revision == revision
    finally:
        exit_thread_turn_lane(store, thread.thread_id)


def test_activity_and_message_are_one_change_of_the_thread(tmp_path):
    """车道一次就拿到的问题：发言登记和用户消息同一笔写进会话记录；已经单独登记过的同一个请求不再算一次。"""
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.user_space.home_layout import home_paths

    home = home_paths(tmp_path)
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.create(owner_id="local/main", title="同一会话")
    path = store.storage.thread_path(thread.thread_id)

    def ask(request_id):
        before = kept_files.stat_file(path).revision
        message = store.messages.append({
            "thread_id": thread.thread_id, "role": "user", "content": f"问题 {request_id}",
            "metadata": {"conversation_request_id": request_id}, "user_activity_request_id": request_id,
        })
        row = store.threads.require(thread.thread_id)
        assert row.last_user_message_id == message.message_id
        assert row.metadata["last_user_activity_request_id"] == request_id
        assert row.metadata["last_user_activity_at"] <= row.updated_at
        return row.metadata["user_activity_generation"], kept_files.stat_file(path).revision - before

    assert ask("one") == (1, 1)
    store.threads.record_user_activity(thread.thread_id, request_id="two")
    assert ask("two") == (2, 1)
    store.messages.append({"thread_id": thread.thread_id, "role": "assistant", "content": "回答"})
    assert store.threads.require(thread.thread_id).metadata["user_activity_generation"] == 2


def test_database_only_direct_and_workspace_conversations_are_found_without_new_dirs(tmp_path):
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.storage_lanes import owner_conversation_roots
    from agent_py_agent.tests.kept_helpers import put_kept

    home = home_paths(tmp_path)
    home.owner_home_dir.mkdir(parents=True)
    direct = home.owner_home_dir / "conversations"
    scoped = home.owner_workspace_dir / "runtime/workspaces/example/conversations"
    for root in (direct, scoped):
        put_kept(root / "threads/thread-one.json", {"thread_id": "thread-one"})
        assert not (root / "threads").exists()
    assert owner_conversation_roots(home) == (direct, scoped)
    assert not direct.exists() and not scoped.exists()


def test_nonblocking_thread_update_and_published_page_use_the_callers_boundaries(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from dataclasses import replace

    home, store, task, _, _ = _fixture(tmp_path, sender="")
    actual_transaction = kept_files.transaction
    waits = []

    @contextmanager
    def observed(root, **kwargs):
        if root == home.owner_home_dir and kept_files.open_transaction(kept_files.db_path_for_root(root, "user")) is None:
            waits.append(kwargs.get("wait_ms"))
        with actual_transaction(root, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(kept_files, "transaction", observed)
    store.threads.update_atomic(task.target_thread_id, lambda row: replace(row, title="正常改名"), blocking=False)
    assert waits[0] == 0

    index = store.session_tasks._list_index()
    index.page(limit=1)
    actual_rows = index._rt_read_page_rows
    snapshots = []

    def observe_rows(conn, *args):
        snapshots.append(conn.in_transaction)
        return actual_rows(conn, *args)

    monkeypatch.setattr(index, "_rt_read_page_rows", observe_rows)
    result = index._published_pages([task.target_thread_id], limit=1)
    assert snapshots == [True]
    assert result[task.target_thread_id]["items"][0]["task_id"] == task.task_id


def test_idle_summary_checks_canonical_messages_inside_owner_write_boundary(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import ConversationStore, store_messages
    from agent_py_agent.agent.conversation.models import ConversationCompactCommit
    from agent_py_agent.agent.user_space.home_layout import home_paths

    home = home_paths(tmp_path)
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.create(owner_id="local/main")
    entry = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "普通消息"})
    hot = store.storage.message_path(thread.thread_id)
    original = store_messages.canonical_message_tail_marker
    marker = original(hot, thread.thread_id)
    observed = []

    def read_marker(path, thread_id):
        conn = kept_files.open_transaction(kept_files.db_path_for_root(home.owner_home_dir, "user"))
        observed.append(conn is not None and conn.in_transaction)
        return original(path, thread_id)

    monkeypatch.setattr(store_messages, "canonical_message_tail_marker", read_marker)
    current = store.threads.require(thread.thread_id)
    updated = store.threads.update_compact_state(
        thread.thread_id, commit=ConversationCompactCommit("摘要", {}, "checkpoint-one", entry.message_id,
                                                           marker["byte_size"], 1, 0),
        expected_generation=current.compact_generation, idle_compact=True,
        expected_user_activity_generation=current.metadata.get("user_activity_generation", 0),
        expected_message_tail=marker,
    )
    assert observed == [True]
    assert updated.summary == "摘要"


def test_bind_and_closeout_take_record_locks_before_the_owner_writer(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from dataclasses import replace

    from agent_py_agent.agent.conversation import ConversationStore, store_threads
    from agent_py_agent.agent.conversation.run_claim import (
        ConversationRunLaneRequest,
        conversation_run_lane,
    )
    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.agent.user_space.home_layout import home_paths

    home = home_paths(tmp_path)
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.create(owner_id="local/main", title="正常会话")
    db = kept_files.db_path_for_root(home.owner_home_dir, "user")
    thread_path = store.storage.thread_path(thread.thread_id)
    claim_path = store.storage.background_claim_path(thread.thread_id)
    paths = {thread_path, claim_path, store.storage.bindings_path, store.storage.user_latest_path}
    seen = []

    def observe(original):
        @contextmanager
        def lock(path, *args, **kwargs):
            if path in paths:
                seen.append(path)
                assert kept_files.open_transaction(db) is None, path.name
            with original(path, *args, **kwargs) as held:
                yield held
        return lock

    for module, name in ((store_threads, "locked_json_path"), (store_threads, "locked_file_transition"),
                         (io, "_locked_json_path")):
        monkeypatch.setattr(module, name, observe(getattr(module, name)))
    store.threads.bind_channel({"thread_id": thread.thread_id, "channel": "tui", "canonical_user_id": "local/main",
                                "channel_user_id": "local/main", "channel_conversation_id": "normal-one"})
    request = ConversationRunLaneRequest(store, thread.thread_id, "task-one", "normal turn", 120, 60, lambda: False)
    with conversation_run_lane(request):
        store.threads.update_display_atomic(thread.thread_id, lambda row: replace(row, model_metrics={"calls": 1}))
    assert set(seen) == paths
    assert store.threads.require(thread.thread_id).model_metrics == {"calls": 1}


def test_append_can_record_activity_in_its_already_held_transaction(tmp_path):
    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.tests.kept_helpers import kept_json

    home = home_paths(tmp_path)
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.create(owner_id="local/main")
    db = kept_files.db_path_for_root(home.owner_home_dir, "user")
    active = []

    def accept(entry, *_):
        writer = kept_files.open_transaction(db)
        assert writer is not None and writer.in_transaction
        store.threads.record_user_activity(entry.thread_id, request_id="combined", thread_locked=True)
        active.append(kept_files.open_transaction(db) is writer)

    entry = store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "一句话",
                                   "metadata": {"conversation_request_id": "combined"}}, after_append_in_tx=accept)
    row = kept_json(store.storage.thread_path(thread.thread_id))
    assert active == [True]
    assert row["last_user_message_id"] == entry.message_id
    assert row["metadata"]["last_user_activity_request_id"] == "combined"
    assert row["metadata"]["user_activity_generation"] == 1
