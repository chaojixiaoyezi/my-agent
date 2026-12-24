"""#207 R3: a detached Goal/Audit task bind reads the transcript tail during a message append.

Binding a detached named Goal or Audit without an explicit context anchor reads
the latest conversation message (``TaskStore.bind`` → ``_task_request_with_context_anchor``).
Task promotion re-binds the active link on every work-tool call, and
``tool_call_runtime`` re-raises a ``DataCorruptionError`` from promotion, so this
read sits on the run path. Every transcript writer appends whole rows under the
transcript writer lock; the anchor read used to run without it and declared a
concurrent writer's in-flight row an unreadable transcript. The interleaving is
forced with events at the real append seam: no sleeps, no timing assumptions.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import ConversationStore, store_tasks
from agent_py_agent.agent.runtime_errors import DataCorruptionError, runtime_error_report

# 只用作卡死保护的等待上限（秒）；正确实现里每个等待都由事件立即放行。
_SAFETY_WAIT_SECONDS = 30


# 函数用途: 在临时目录建立会话存储、线程和一条已有消息，不触碰真实 owner。
def _conversation(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "internal",
        "channel_conversation_id": "goal-thread", "channel_user_id": "owner",
    })
    store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "start the nightly goal"})
    return store, thread


# 函数用途: 生成命名 Goal 的 detached 绑定请求；不带 context anchor，与任务晋升重绑时的请求同形。
def _detached_goal(thread_id: str) -> dict:
    return {
        "thread_id": thread_id, "task_id": "goal-task-nightly", "goal": "nightly report",
        "status": "active", "work_kind": "goal", "work_name": "nightly",
        "cancellation_scope": "detached",
    }


# 函数用途: 前台消息追加在途时绑定 detached Goal，读取者在转录写锁上等完整行，锚点落在完整的最新消息上。
def test_detached_goal_bind_waits_for_in_flight_message_append(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        store, thread = _conversation(tmp_path)
        transcript = store.storage.message_path(thread.thread_id)
        half_written, release, reader_progress = threading.Event(), threading.Event(), threading.Event()
        actor: dict[str, int] = {}
        outcome: dict[str, object] = {}
        original_write = json_io._write_all_bytes

        # 只让写者这一行分两半落盘：前半写入后停在转录写锁内，等测试放行再写后半（含行尾 LF）。
        def split_write(descriptor, data):
            if threading.get_ident() != actor.get("writer"):
                return original_write(descriptor, data)
            try:
                opened = os.fstat(descriptor)
                target = transcript.stat()
            except OSError:
                return original_write(descriptor, data)
            if (opened.st_dev, opened.st_ino) != (target.st_dev, target.st_ino):
                return original_write(descriptor, data)
            cut = len(data) // 2
            original_write(descriptor, data[:cut])
            half_written.set()
            assert release.wait(_SAFETY_WAIT_SECONDS)
            original_write(descriptor, data[cut:])
            return None

        monkeypatch.setattr(json_io, "_write_all_bytes", split_write)
        real_lock = store_tasks.locked_json_path

        # 修复后绑定者会在转录写锁上排队：入队前报告进度，测试据此放行写者，不靠睡眠猜时序。
        def observed_lock(path, **options):
            if Path(path) == transcript and threading.get_ident() == actor.get("reader"):
                reader_progress.set()
            return real_lock(path, **options)

        monkeypatch.setattr(store_tasks, "locked_json_path", observed_lock)

        def append_message():
            actor["writer"] = threading.get_ident()
            outcome["message"] = store.messages.append({
                "thread_id": thread.thread_id, "role": "assistant", "content": "working " + "x" * 3000,
            })

        def bind_goal():
            actor["reader"] = threading.get_ident()
            try:
                outcome["link"] = store.tasks.bind(_detached_goal(thread.thread_id))
            except BaseException as exc:  # noqa: BLE001 - 由主线程断言具体失败
                outcome["error"] = exc
            finally:
                reader_progress.set()

        writer = threading.Thread(target=append_message)
        writer.start()
        assert half_written.wait(_SAFETY_WAIT_SECONDS)
        reader = threading.Thread(target=bind_goal)
        reader.start()
        assert reader_progress.wait(_SAFETY_WAIT_SECONDS)
        release.set()
        writer.join(_SAFETY_WAIT_SECONDS)
        reader.join(_SAFETY_WAIT_SECONDS)
        assert not writer.is_alive() and not reader.is_alive()

        error = outcome.get("error")
        assert error is None, f"detached goal bind failed: {type(error).__name__}: {error}"
        link = outcome["link"]
        assert link.status == "active" and link.cancellation_scope == "detached"
        assert link.context_anchor_message_id == outcome["message"].message_id
        rows = [json.loads(line) for line in transcript.read_bytes().decode("utf-8").splitlines() if line.strip()]
        assert [row["role"] for row in rows] == ["user", "assistant"]


# 函数用途: 无在途写者时持锁仍读到的坏尾行是真实损坏：绑定照旧拒绝，不建任务链接，并给出记录族、不变量与线程键。
def test_damaged_transcript_tail_still_refuses_detached_binding_with_named_family(tmp_path):
    store, thread = _conversation(tmp_path)
    transcript = store.storage.message_path(thread.thread_id)
    with open(transcript, "ab") as handle:
        handle.write(b'{"message_id": "msg-damaged", \n')

    with pytest.raises(DataCorruptionError) as caught:
        store.tasks.bind(_detached_goal(thread.thread_id))

    assert str(caught.value) == "conversation transcript is unavailable for detached task binding"
    assert store.tasks.load("goal-task-nightly") is None
    detail = runtime_error_report(caught.value, context="agent.run")["corruption"]
    assert detail == {
        "record_family": "conversation.messages",
        "invariant": "complete_jsonl_rows_under_writer_lock",
        "record_key": f"thread:{thread.thread_id}",
        "raise_site": "agent.conversation.store_tasks._task_request_with_context_anchor",
    }
