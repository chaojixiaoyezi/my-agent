"""回合内未提交的会话变化不能在回滚后重新出现。"""

from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.store_threads import (
    enter_thread_turn_lane,
    exit_thread_turn_lane,
    flush_thread_overlay,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.kept_helpers import kept_json


@pytest.fixture(params=["local/main", "feishu"])
def owner_thread(tmp_path, request):
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    if request.param == "feishu":
        owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_turn")).home_dir
    with kept_files.writable_process_scope(True):
        store = ConversationStore(owner / "conversations")
        thread = store.threads.create(owner_id=request.param, title="当前会话")
        enter_thread_turn_lane(store, thread.thread_id)
        try:
            yield owner, store, thread
        finally:
            exit_thread_turn_lane(store, thread.thread_id)
            kept_files.close_connections(owner, scope="user")


def test_rolled_back_display_is_not_flushed_on_closeout(owner_thread):
    owner, store, thread = owner_thread
    path = store.storage.thread_path(thread.thread_id)
    before = kept_files.stat_file(path).revision
    with pytest.raises(OSError, match="回滚"):
        with kept_files.transaction(owner, scope="user"):
            store.threads.update_display_atomic(thread.thread_id, lambda row: replace(row, model_metrics={"calls": 1}))
            raise OSError("回滚")
    flush_thread_overlay(store, thread.thread_id)
    assert kept_files.stat_file(path).revision == before
    assert store.threads.require(thread.thread_id).model_metrics == thread.model_metrics
    assert kept_json(path).get("model_metrics", {}) == thread.model_metrics


def test_aborted_revision_cannot_replace_a_previous_display(owner_thread):
    owner, store, thread = owner_thread
    store.threads.update_display_atomic(thread.thread_id, lambda row: replace(row, model_metrics={"calls": 3}))
    with pytest.raises(OSError, match="回滚"):
        with kept_files.transaction(owner, scope="user"):
            store.threads.update_atomic(thread.thread_id, lambda row: replace(row, title="未完成"))
            assert store.threads.require(thread.thread_id).title == "未完成"
            raise OSError("回滚")
    flush_thread_overlay(store, thread.thread_id)
    row = store.threads.require(thread.thread_id)
    assert row.model_metrics == {"calls": 3}
    assert row.title == thread.title


def test_read_during_rollback_cannot_poison_the_next_revision(owner_thread):
    owner, store, thread = owner_thread
    with pytest.raises(OSError, match="回滚"):
        with kept_files.transaction(owner, scope="user"):
            store.threads.update_atomic(thread.thread_id, lambda row: replace(row, title="未完成"))
            assert store.threads.require(thread.thread_id).title == "未完成"
            raise OSError("回滚")
    with kept_files.transaction(owner, scope="user"):
        store.threads.update_atomic(thread.thread_id, lambda row: replace(row, title="新标题"))
        assert store.threads.require(thread.thread_id).title == "新标题"
