"""会话的持久位置索引点文件随会话留存搬移与线程删除一起处理，不留无人认领的派生孤儿。"""
from __future__ import annotations

import os

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.transcript_position_index import positions_name
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.tests.test_plugin_host_thread_and_model_settings import (
    case,  # noqa: F401  (pytest fixture)
)


# 函数用途: 建一个有一条消息的会话并返回 (store 根目录, 线程, 热转写本路径)。
def _conversation(tmp_path):
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    thread = store.threads.get_or_create({
        "canonical_user_id": "user", "channel": "internal", "channel_conversation_id": "chat",
        "channel_user_id": "user",
    })
    store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "原文"})
    return root, store.threads.require(thread.thread_id), store.storage.message_path(thread.thread_id)


# 函数用途: 验证留存收集的会话成员包含已存在的位置索引点文件，不存在时不多收、也不报错。
def test_retention_collects_the_position_sidecar_with_the_transcript(tmp_path):
    root, thread, hot = _conversation(tmp_path)
    sidecar = hot.with_name(positions_name(hot))
    related, errors = scan._conversation_related_paths(root, thread)
    assert not errors and sidecar.resolve() not in related and hot.resolve() in related
    sidecar.write_bytes(b"derived\n")
    related, errors = scan._conversation_related_paths(root, thread)
    assert not errors and sidecar.resolve() in related and hot.resolve() in related


# 函数用途: 验证位置索引点文件被换成链接时整会话按原规则保守保留（报结构化错误），不跟随链接搬移。
def test_retention_keeps_the_conversation_when_the_sidecar_is_a_link(tmp_path):
    root, thread, hot = _conversation(tmp_path)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"not owned\n")
    os.symlink(outside, hot.with_name(positions_name(hot)))
    _related, errors = scan._conversation_related_paths(root, thread)
    assert [error.error_code for error in errors] == ["MEMORY_RETENTION_CONVERSATION_TRANSCRIPT_INVALID"]
    assert outside.read_bytes() == b"not owned\n"


# 函数用途: 验证按线程清理位置索引，遇到链接时保留源文件，移除链接后可续跑。
def test_delete_thread_removes_its_position_sidecar_only(case):  # noqa: F811
    storage = case.store.storage
    other = case.store.threads.create(owner_id=case.home.owner_id, owner_home=str(case.home.home_dir))
    sidecars = {}
    for row in (case.thread, other):
        case.store.messages.append({"thread_id": row.thread_id, "role": "user", "content": "body"})
        path = storage.message_path(row.thread_id)
        sidecars[row.thread_id] = path.with_name(positions_name(path))
        sidecars[row.thread_id].write_bytes(b"derived\n")
    assert case.service.delete_thread({"thread_id": case.thread.thread_id})["deleted"] is True
    assert not storage.message_path(case.thread.thread_id).exists()
    assert not sidecars[case.thread.thread_id].exists()
    assert sidecars[other.thread_id].read_bytes() == b"derived\n"

    outside = case.home.home_dir / "outside.bin"
    outside.write_bytes(b"not owned\n")
    sidecars[other.thread_id].unlink()
    os.symlink(outside, sidecars[other.thread_id])
    params = {"thread_id": other.thread_id}
    hot = storage.message_path(other.thread_id)
    before = hot.read_bytes()
    pending = case.service.delete_thread(params)
    assert pending["deleted"] is False and pending["cleanup_pending"] is True
    assert pending["cleanup_code"] == "THREAD_DELETE_STORAGE_BLOCKED"
    assert hot.read_bytes() == before
    assert sidecars[other.thread_id].is_symlink() and outside.read_bytes() == b"not owned\n"

    sidecars[other.thread_id].unlink()
    assert case.service.delete_thread(params)["deleted"] is True
    assert not storage.message_path(other.thread_id).exists()
    assert outside.read_bytes() == b"not owned\n"


def test_delete_thread_wins_against_a_late_display_checkpoint(case, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import pytest

    from agent_py_agent.agent.conversation.display_checkpoint import display_checkpoint_metadata
    from agent_py_agent.agent.conversation.transcript_position_index import transcript_derived_paths

    store, tid = case.store, case.thread.thread_id
    hot = store.storage.message_path(tid)
    store.messages.append({"thread_id": tid, "role": "user", "content": "original"})
    family = transcript_derived_paths(hot)
    for member in (family[0], *family[2:]):
        member.write_bytes(b"derived")
    expected_request = f"bg-main:{tid}:original"
    metadata = display_checkpoint_metadata(thread_id=tid, task_id="", request_id=expected_request,
        kind="system_message", phase="completed", block_id=f"{expected_request}:one", payload={"text": "late"})
    assert metadata is not None

    prechecked, resume = Event(), Event()
    require = store.messages._require_thread

    def require_with_barrier(thread_id):
        thread = require(thread_id)
        if not prechecked.is_set():
            prechecked.set()
            assert resume.wait(30)
        return thread

    monkeypatch.setattr(store.messages, "_require_thread", require_with_barrier)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.messages.append_display_checkpoint, tid, metadata)
        try:
            assert prechecked.wait(30)
            assert case.service.delete_thread({"thread_id": tid})["deleted"]
        finally:
            resume.set()
        with pytest.raises(KeyError):
            future.result(timeout=30)
    assert not hot.exists() and not any(member.exists() for member in family)
