"""会话列表：排在第一的会话再说话，它那一行不重写；名单的先后和内容仍然始终是对的。"""
from __future__ import annotations

import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_threads import _clear_cached_threads
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.kept_helpers import use_every_family


@pytest.fixture(params=["feishu", "local"])
def store(request, tmp_path):
    root = home_paths(tmp_path / "home").root
    identity = OwnerIdentity.provider_user("feishu", "ou_first") if request.param == "feishu" else OwnerIdentity.local_main()
    home = ensure_owner_home(root, identity).home_dir
    use_every_family(home)
    yield ConversationStore(home / "conversations")
    kept_files.close_connections()


def _open(store, name):
    return store.threads.get_or_create({
        "canonical_user_id": "u", "channel": "tui", "channel_conversation_id": name, "channel_user_id": "u", "title": name,
    }).thread_id


def _speak(store, thread_id, at):
    store.threads.write(replace(store.threads.require(thread_id), updated_at=at))


def _rows(store):
    index = store.threads._get_read_index()
    with kept_files.read_connection(index._rt_info.owner_root, scope="user") as conn:
        return {row[0]: (row[1], row[2]) for row in conn.execute("SELECT path, sort_at, stamp FROM threadlist_entries")}


def _writes(store, act):
    """这段事里改了几行 threadlist_entries。"""
    index = store.threads._get_read_index()
    seen = []
    with kept_files.transaction(index._rt_info.owner_root, scope="user", durable=False) as conn:
        conn.set_trace_callback(lambda sql: seen.append(sql) if "threadlist_entries" in sql and not sql.lstrip().upper().startswith("SELECT") else None)
        try:
            act()
        finally:
            conn.set_trace_callback(None)
    return seen


def _shown(store):
    """每一种读法给出的先后（新的在前），内容都要是会话自己现在的样子。"""
    _clear_cached_threads()
    index = store.threads._get_read_index()
    published = index.page(projection_only=True)
    page, first = index.page(), index.first_pages([""])[""]
    for answer in (published, page, first):
        assert answer["coverage"] == "complete" and answer["load_errors"] == []
        assert all(item["updated_at"] == store.threads.require(item["thread_id"]).updated_at for item in answer["items"])
    listed, errors = index.report(limit=50)
    assert errors == [] and [item.updated_at for item in listed] == sorted(item.updated_at for item in listed)
    names = [item["thread_id"] for item in published["items"]]
    assert names == [item["thread_id"] for item in page["items"]] == [item["thread_id"] for item in first["items"]]
    assert names == [item.thread_id for item in reversed(listed)]
    return names


def test_the_first_conversation_speaks_again_without_rewriting_its_row(store):
    a, b, c = (_open(store, name) for name in "abc")
    base = time.time() + 100
    for step, thread_id in enumerate((a, b, c)):
        _speak(store, thread_id, base + step)
    assert _shown(store) == [c, b, a]

    before = _rows(store)
    for step in range(1, 5):
        assert _writes(store, lambda step=step: _speak(store, c, base + 10 + step)) == []
        assert _shown(store) == [c, b, a]
    assert _rows(store) == before


def test_another_conversation_takes_over_and_the_old_first_row_is_settled(store):
    a, b, c = (_open(store, name) for name in "abc")
    base = time.time() + 100
    for step, thread_id in enumerate((a, b, c)):
        _speak(store, thread_id, base + step)
    _speak(store, c, base + 50)
    assert _rows(store)[f"{c}.json"][0] == base + 2

    _speak(store, a, base + 60)
    assert _shown(store) == [a, c, b]
    assert _rows(store)[f"{c}.json"][0] == base + 50 and _rows(store)[f"{a}.json"][0] == base + 60


def test_a_change_with_an_earlier_time_does_not_jump_ahead(store):
    a, b, c = (_open(store, name) for name in "abc")
    base = time.time() + 100
    for step, thread_id in enumerate((a, b, c)):
        _speak(store, thread_id, base + step)
    _speak(store, c, base + 50)

    _speak(store, b, base + 30)  # 比 c 行里记的晚，比 c 真正的时间早
    assert _shown(store) == [c, b, a]

    _speak(store, c, base - 5)  # 第一名自己的时间倒退：照实重写
    assert _shown(store) == [b, a, c]


def test_the_page_position_stays_valid_while_the_first_conversation_speaks(store):
    names = [_open(store, str(number)) for number in range(5)]
    base = time.time() + 100
    for step, thread_id in enumerate(names):
        _speak(store, thread_id, base + step)
    index = store.threads._get_read_index()
    first = index.page(limit=2, projection_only=True)
    _speak(store, names[-1], base + 70)
    rest = index.page(limit=10, cursor=first["next_cursor"], projection_only=True)
    assert first["coverage"] == rest["coverage"] == "complete"
    assert [item["thread_id"] for item in first["items"] + rest["items"]] == names[::-1]


def test_a_record_changed_behind_the_list_is_noticed(store):
    a, b = _open(store, "a"), _open(store, "b")
    base = time.time() + 100
    _speak(store, a, base)
    _speak(store, b, base + 1)
    _speak(store, b, base + 9)
    path = store.storage.thread_path(a)
    body = kept_files.read(path).replace(f'"updated_at": {base}'.encode(), f'"updated_at": {base + 20}'.encode())
    kept_files.write(path, body)  # 没有登记进名单的改动

    _clear_cached_threads()
    index = store.threads._get_read_index()
    assert index.page(projection_only=True)["coverage"] in ("stale", "partial")
    assert [item["thread_id"] for item in index.page()["items"]] == [a, b]
    assert _shown(store) == [a, b]
    assert _rows(store)[f"{b}.json"][0] == base + 9


def test_deleting_the_first_conversation_leaves_the_others_in_order(store):
    a, b, c = (_open(store, name) for name in "abc")
    base = time.time() + 100
    for step, thread_id in enumerate((a, b, c)):
        _speak(store, thread_id, base + step)
    _speak(store, c, base + 40)
    from agent_py_agent.agent.conversation.thread_read_index import publish_thread

    path = store.storage.thread_path(c)
    kept_files.remove(path)
    publish_thread(store.threads, path)
    assert _shown(store) == [b, a]


@pytest.mark.parametrize("gone", ["moved", "deleted"])
def test_a_conversation_that_leaves_while_the_list_is_read_is_not_silently_missing(store, monkeypatch, gone):
    a, b = _open(store, "a"), _open(store, "b")
    base = time.time() + 100
    _speak(store, a, base)
    _speak(store, b, base + 1)
    index = store.threads._get_read_index()
    here = store.threads.require(a).workspace_root

    def leave():
        if gone == "moved":
            store.threads.write(replace(store.threads.require(b), workspace_root=f"{here}/elsewhere"))
        else:
            kept_files.remove(store.storage.thread_path(b))

    def leaving_once(name):
        real, left = getattr(type(index), name), []

        def read(self, *args, **options):
            if not left:
                left.append(1)
                leave()
            return real(self, *args, **options)
        monkeypatch.setattr(type(index), name, read)

    # 名单里先取到 b，还没读它的正文，它就走了：要么重取出 a，要么说明这份名单不完整。
    leaving_once("_append_legacy_page_item")
    page = index.page(limit=1, filter_key=here)
    assert [item["thread_id"] for item in page["items"]] == [a] or page["coverage"] == "partial"
    store.threads.write(replace(store.threads.require(a), workspace_root=here, updated_at=base + 2))

    b = _open(store, "c")
    _speak(store, b, base + 3)
    leaving_once("_oversize")
    listed, errors = index.report(limit=1, workspace_dir=here)
    assert [item.thread_id for item in listed] == [a] or [error["error_code"] for error in errors] == ["THREAD_INDEX_PARTIAL"]
