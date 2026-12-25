"""消息目录被换成指向别人目录的链接：没有冷热清单的会话也一律拒绝，任何读口都读不到别人的一个字。"""
from __future__ import annotations

import json
import time

import pytest

from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.message_selection import select_message_snapshot

SECRET = "这是另一个人的私密内容"


def _recent(store, thread_id):
    rows, errors = store.messages.recent_report(thread_id, limit=10)
    return [row.content for row in rows], errors


def _everything(store, thread_id):
    rows, errors = store.messages.recent_report(thread_id, limit=0)
    return [row.content for row in rows], errors


def _projection(store, thread_id):
    return store.messages.recent_projection_report(thread_id, limit=5, project=lambda row: row.content)


def _visit(store, thread_id):
    seen = []
    errors = store.messages.visit_all_report(thread_id, lambda row: seen.append(row.content))
    return seen, errors


def _page(store, thread_id):
    page = store.messages.history_page_report(thread_id)
    return [row.content for row in page.rows], list(page.errors)


def _snapshot(store, thread_id):
    return [row.content for row in select_message_snapshot(store.messages, thread_id)], []


READERS = {
    "recent": _recent, "everything": _everything, "projection": _projection,
    "visit": _visit, "page": _page, "snapshot": _snapshot,
}


@pytest.fixture
def two_people(tmp_path):
    """两个人各有一个同名会话文件；返回本人的存储、会话号和把消息目录换成链接的动作。"""
    mine = ConversationStore(tmp_path / "owners" / "local" / "main" / "conversations")
    other = ConversationStore(tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_other" / "conversations")
    thread = mine.threads.create(owner_id="local/main", title="我的会话")
    mine.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "我自己的话"})
    folder = mine.storage.message_path(thread.thread_id).parent
    foreign = other.storage.message_path(thread.thread_id)
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text(json.dumps({
        "message_id": "foreign", "thread_id": thread.thread_id, "role": "user", "content": SECRET,
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    def swap():
        folder.rename(folder.with_name("saved-messages"))
        folder.symlink_to(foreign.parent, target_is_directory=True)

    return mine, thread.thread_id, swap


@pytest.mark.parametrize("looked_before", [False, True])
def test_no_reader_follows_a_message_folder_that_became_a_link(two_people, looked_before):
    store, thread_id, swap = two_people
    if looked_before:
        # 目录够旧以后，“这里没有清单”会被记住；记住的结论不能用在换进来的链接上。
        time.sleep(CACHE_TRUST_AGE_SECONDS + 0.1)
        for read in READERS.values():
            assert read(store, thread_id) == (["我自己的话"], [])
    swap()
    for name, read in READERS.items():
        try:
            contents, errors = read(store, thread_id)
        except OSError as refused:
            assert SECRET not in str(refused), name
            continue
        assert contents == [], name
        assert errors, f"{name}: 读不到也要说明原因，不能当成空会话"
        assert SECRET not in str(errors), name


def test_nothing_is_written_through_a_message_folder_that_became_a_link(two_people):
    store, thread_id, swap = two_people
    swap()
    path = store.storage.message_path(thread_id)
    before = path.read_bytes()
    with pytest.raises((OSError, ValueError)):
        store.messages.append({"thread_id": thread_id, "role": "user", "content": "写到别人那里去了"})
    assert path.read_bytes() == before
