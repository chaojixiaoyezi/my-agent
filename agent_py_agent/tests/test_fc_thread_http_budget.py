"""个人会话写权与原路径锁共用一次请求的期限。"""

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths


@pytest.fixture
def conversation(tmp_path):
    owner = home_paths(tmp_path).owner_home_dir
    with kept_files.writable_process_scope(True):
        store = ConversationStore(owner / "conversations")
        try:
            yield owner, store, store.threads.create(owner_id="local/main", title="当前")
        finally:
            kept_files.close_connections(owner, scope="user")


@pytest.mark.parametrize("replace_all", [False, True])
def test_write_uses_the_http_budget_once(conversation, monkeypatch, replace_all):
    owner, store, thread = conversation
    waits = []
    begin = kept_files._begin_write

    def observe(conn, db_path, wait_ms, *, observe_wait=False):
        if db_path == kept_files.db_path_for_root(owner, "user"):
            waits.append(wait_ms)
        return begin(conn, db_path, wait_ms, observe_wait=observe_wait)

    monkeypatch.setattr(kept_files, "_begin_write", observe)
    with io.gateway_request_deadline_scope(1, http=True):
        if replace_all:
            store.threads.write(replace(thread, title="已更新"))
        else:
            store.threads.update_atomic(thread.thread_id, lambda row: replace(row, title="已更新"))
    assert len(waits) == 1 and waits[0] is not None and 0 <= waits[0] <= 1000


def test_busy_owner_does_not_start_http_effect(conversation):
    owner, store, thread = conversation
    with closing(sqlite3.connect(kept_files.db_path_for_root(owner, "user"))) as other:
        other.execute("BEGIN IMMEDIATE")
        with io.gateway_request_deadline_scope(0.1, http=True):
            with pytest.raises(io.GatewayLockDeadlineExpired) as refused:
                store.threads.update_atomic(thread.thread_id, lambda row: replace(row, title="迟到"))
            assert refused.value.effect_outcome == "not_started"
    assert store.threads.require(thread.thread_id).title == "当前"
