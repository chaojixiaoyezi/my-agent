"""线程直接改行时仍须遵守网关写者的原有边界。"""

from dataclasses import replace

import pytest

from agent_py_agent.agent.contracts.optimization_contracts import StoreSchemaNewerError
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.store_threads import (
    enter_thread_turn_lane,
    exit_thread_turn_lane,
    flush_thread_overlay,
)
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.tests.kept_helpers import kept_json, put_kept


@pytest.fixture
def conversation(tmp_path):
    owner = home_paths(tmp_path).owner_home_dir
    with kept_files.writable_process_scope(True):
        store = ConversationStore(owner / "conversations")
        try:
            thread = store.threads.create(owner_id="local/main")
            yield store, thread.thread_id, store.storage.thread_path(thread.thread_id)
        finally:
            kept_files.close_connections(owner, scope="user")


def test_thread_update_marks_effect_only_on_write(conversation):
    store, thread_id, path = conversation
    with io.gateway_request_deadline_scope(30, http=True):
        before = kept_files.stat_file(path).revision
        store.threads.update_atomic(thread_id, lambda row: row)
        assert not io.gateway_request_effect_started()
        store.threads.update_atomic(thread_id, lambda row: replace(row, title="改名"))
        assert kept_files.stat_file(path).revision == before + 1
        assert io.gateway_request_effect_started()


def test_staged_thread_marks_effect_on_flush(conversation):
    store, thread_id, path = conversation
    enter_thread_turn_lane(store, thread_id)
    try:
        with io.gateway_request_deadline_scope(30, http=True):
            store.threads.update_display_atomic(thread_id, lambda row: replace(row, model_metrics={"calls": 1}))
            assert not io.gateway_request_effect_started()
            assert flush_thread_overlay(store, thread_id)
            assert kept_json(path)["model_metrics"] == {"calls": 1}
            assert io.gateway_request_effect_started()
    finally:
        exit_thread_turn_lane(store, thread_id)


@pytest.mark.parametrize("gate", ["schema", "size"])
def test_unwritable_thread_stops_before_invoking_updater(conversation, gate):
    store, thread_id, path = conversation
    extra = {"schema_generation": 2} if gate == "schema" else {"title": "x" * io.GATEWAY_RECORD_MAX_BYTES}
    put_kept(path, {**kept_json(path), **extra})
    before = kept_files.stat_file(path).revision
    called = []
    with io.gateway_request_deadline_scope(30, http=True):
        with pytest.raises(StoreSchemaNewerError if gate == "schema" else ValueError):
            store.threads.update_atomic(thread_id, lambda row: called.append(row.thread_id) or replace(row, title="改名"))
        assert not io.gateway_request_effect_started()
    assert not called and kept_files.stat_file(path).revision == before
