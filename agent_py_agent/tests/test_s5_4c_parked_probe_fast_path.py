"""S5-4c：停泊探针对未变的普通布局线程只做两次 lstat（hot 文件与 manifest），不再每 2 秒做一次 nofollow 目录遍历。

- 1,000 条停泊长轮询的 S5 门上，停泊线程每秒约 500 次完整观测（store 根 lstat/open/fstat、逐级 openat、manifest
  ENOENT、fstat、文件 stat、os.access、close），停泊 CPU 10.9% 单核，门槛 5%。现在基线是普通布局的单文件观测时，
  探针先按绝对路径 lstat hot 文件，与基线逐项相同且 manifest 仍不存在就返回基线；有任何差异（含出现 manifest）都交
  原完整观测判定，唤醒结论不变。
"""
from __future__ import annotations

import os

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import idle_notice_page as page
from agent_py_agent.agent.gateway_parts.idle_notice_page import capture_notice_watch

# 同尺寸原位改写后把 mtime 推后的量（纳秒）：粗粒度时间戳的文件系统上也确定地改变 mtime。
_MTIME_STEP_NS = 1_000_000_000


# LLM: 真实会话存储，可选先写一条消息；只在 tmp_path 下读写。
# 函数用途: 建一个会话存储与线程。
def _store_with_thread(tmp_path, *, message=True):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "owner-a", "channel": "chat"}).thread_id
    if message:
        _append(store, thread_id, "one")
    return store, thread_id


# 函数用途: 经真实写口给线程追加一条助手消息。
def _append(store, thread_id, content):
    store.messages.append({"thread_id": thread_id, "role": "assistant", "content": content})


# LLM: 包住完整观测并记下每次调用，原样委托真实实现。
# 函数用途: 统计 nofollow 完整观测的次数。
def _count_full_observations(monkeypatch):
    calls = []
    real = page._plain_message_source_stamp

    # 函数用途: 记一次调用后委托真实完整观测。
    def counted(store, thread_id):
        calls.append(thread_id)
        return real(store, thread_id)

    monkeypatch.setattr(page, "_plain_message_source_stamp", counted)
    return calls


# LLM: 基线照原完整观测；之后未变的探针不再遍历目录，给出的观测与完整观测的文件部分相同。
# 函数用途: 锁定未变的普通线程探针走 lstat 快路径。
def test_unchanged_plain_thread_is_probed_without_the_directory_walk(tmp_path, monkeypatch):
    store, thread_id = _store_with_thread(tmp_path)
    expected = page._plain_message_source_stamp(store, thread_id)[-1]
    calls = _count_full_observations(monkeypatch)
    watch = capture_notice_watch(store, thread_id, None)
    assert calls == [thread_id], "基线照原完整观测"
    for _ in range(5):
        stamp = watch.read_stamp()
        assert stamp[0] == expected
        assert not watch.changed(stamp)
    assert calls == [thread_id], "撤修复：未变的普通线程每次探针都做 nofollow 目录遍历"


# LLM: 追加、同尺寸原位改写、换文件、删除、hot 文件未变而出现 manifest（换段的准备阶段）都要唤醒；有差异时一律交
#   完整观测判定（不由快路径下结论）。
# 函数用途: 锁定消息源的每类变化都唤醒停泊探针。
@pytest.mark.parametrize("change", ["append", "same_size_rewrite", "replace", "delete", "manifest"])
def test_every_change_is_judged_by_the_full_observation_and_wakes(tmp_path, monkeypatch, change):
    store, thread_id = _store_with_thread(tmp_path)
    path = store.storage.message_path(thread_id)
    calls = _count_full_observations(monkeypatch)
    watch = capture_notice_watch(store, thread_id, None)
    if change == "append":
        _append(store, thread_id, "two")
    elif change == "same_size_rewrite":
        data = path.read_bytes()
        with path.open("r+b") as handle:
            handle.write(data)
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + _MTIME_STEP_NS))
    elif change == "replace":
        copy = path.with_name(path.name + ".tmp")
        copy.write_bytes(path.read_bytes())
        os.replace(copy, path)
    elif change == "delete":
        path.unlink()
    else:
        path.with_suffix(".manifest.json").write_text("{}", encoding="utf-8")
    assert watch.changed(watch.read_stamp()), f"{change} 必须唤醒停泊探针"
    assert len(calls) == 2, "差异一律交完整观测判定"


# LLM: 没有消息文件的线程：两者都还不存在时不唤醒、也不遍历目录；只出现 manifest 时交完整观测（分段布局），与原来
#   一样唤醒；首条消息唤醒。
# 函数用途: 锁定空线程基线的快路径与它的两个退出条件。
def test_empty_thread_stays_parked_until_its_first_message_or_a_manifest(tmp_path, monkeypatch):
    store, thread_id = _store_with_thread(tmp_path, message=False)
    path = store.storage.message_path(thread_id)
    calls = _count_full_observations(monkeypatch)
    watch = capture_notice_watch(store, thread_id, None)
    assert watch._before[0] == ()
    for _ in range(3):
        assert not watch.changed(watch.read_stamp())
    assert calls == [thread_id], "撤修复：空线程每次探针都做目录遍历"
    manifest = path.with_suffix(".manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("{}", encoding="utf-8")
    assert watch.changed(watch.read_stamp()), "只有 manifest 时交完整观测判定，与原来一样唤醒"
    manifest.unlink()
    later = capture_notice_watch(store, thread_id, None)
    _append(store, thread_id, "first")
    assert later.changed(later.read_stamp()), "首条消息唤醒"


# LLM: 停泊表对同一来源每批只读一次 stamp，各连接比较自己的基线：快路径只在与基线相同时返回基线，所以共享的 stamp
#   总是此刻的观测，追加之前停泊的连接照样被唤醒。
# 函数用途: 锁定快路径给出的共享 stamp 对另一基线的连接仍然正确。
def test_a_stamp_shared_across_watches_of_one_thread_is_the_current_observation(tmp_path):
    store, thread_id = _store_with_thread(tmp_path)
    before = capture_notice_watch(store, thread_id, None)
    _append(store, thread_id, "two")
    after = capture_notice_watch(store, thread_id, None)
    shared = after.read_stamp()
    assert not after.changed(shared)
    assert before.changed(shared), "追加之前停泊的连接必须被唤醒"
