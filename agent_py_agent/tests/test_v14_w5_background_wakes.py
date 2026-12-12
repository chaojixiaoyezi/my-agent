"""W5：真实派活、claim、队列与消费；只有模型生成由 Event 控制。"""
import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation import runtime as runtime_module
from agent_py_agent.agent.conversation import store_wake_publication as publication_module
from agent_py_agent.agent.conversation.models import ConversationThread, WakeSignal
from agent_py_agent.agent.conversation.session_tasks import SESSION_TASK_TERMINAL_STATUSES
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.wake_poison import ledger_corrupt_decision
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_business_v12_background_scheduling import refresh_projections


# LLM: 生成器只替代外部模型；事件在首个流片段之后发布，记录真实调用重叠并在finally归还计数。
# 类用途: 让退休、第二次调度和取消严格发生在同一业务生成期间。
class StreamingModel:
    name = "w5-controlled-model"

    def __init__(self, *, block=False):
        self.calls = self.active = self.peak = 0
        self.lock, self.first_chunk, self.release = Lock(), Event(), Event()
        self.claims = []
        if not block:
            self.release.set()

    def generate(self, prompt, on_chunk=None, **kwargs):
        with self.lock:
            self.calls += 1
            number = self.calls
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if on_chunk:
                on_chunk("正在处理")
            self.first_chunk.set()
            assert self.release.wait(15), "test did not release streamed model"
            return ModelResponse(text=f"W5_RESULT_{number}", backend=self.name)
        finally:
            with self.lock:
                self.active -= 1






def task_wakes(store, task_id):
    return [wake for wake in store.wakes.pending(limit=0)
        if wake.reason == "session_task" and wake.metadata.get("session_task_id") == task_id]


def finals(store, thread_id):
    messages, errors = store.messages.recent_report(thread_id, limit=100)
    assert not errors
    return [message for message in messages if message.role == "assistant" and message.content.strip()]










@pytest.mark.parametrize("left,right,expected", [("A", "B", False), ("", "", False),
    ("A", "", False), ("A", "A", True)])
def test_only_same_nonempty_session_task_identity_can_batch(left, right, expected):
    first = WakeSignal("wake-first", "thread", reason="session_task", metadata={"session_task_id": left})
    second = replace(first, wake_signal_id="wake-second", metadata={"session_task_id": right})
    assert runtime_module._same_reason_wake_batch(first, second) is expected
















# LLM: 使用真实队列和临时owner；测试索引只定位、canonical才决定责任。
# 函数用途: 建立store专用夹具，不启动模型、网关或生产home。
def responsibility_store(tmp_path):
    store = ConversationStore(tmp_path / "responsibility")
    store.threads.write(ConversationThread(thread_id="thread-responsibility", canonical_user_id="user"))
    return store


# LLM: 不改dedupe格式，不把同task的不同事件强行合并。
# 函数用途: 在同一任务发布一个普通、无键或带键事件。
def responsibility_raise(store, key="dispatch", task="stask-responsibility", **extra):
    return store.wakes.raise_signal({"thread_id": "thread-responsibility", "reason": "session_task",
        "metadata": {"session_task_id": task}, "dedupe_key": key, **extra})


# LLM: 报告只输出定位事实，断言不依赖描述文字或内部SQL布局。
# 函数用途: 对同一任务读取完整责任报告。
def responsibility_report(store, task="stask-responsibility"):
    return store.wakes.task_responsibility_report("thread-responsibility", task)


# LLM: 同task保留多事件；处理和隔离消除旧责任，人工重放恢复原责任。
# 函数用途: 覆盖带键、无键、handled、quarantine、replay与新一代发布。
def test_store_responsibility_lifecycle_and_distinct_events(tmp_path):
    store = responsibility_store(tmp_path)
    assert responsibility_report(store) == ([], None)
    first = responsibility_raise(store)
    second = responsibility_raise(store, "")
    rows, error = responsibility_report(store)
    assert error is None
    assert {row["wake_signal_id"] for row in rows} == {first.wake_signal_id, second.wake_signal_id}
    store.wakes.mark_handled(first.wake_signal_id)
    rows, error = responsibility_report(store)
    assert error is None and [row["wake_signal_id"] for row in rows] == [second.wake_signal_id]
    store.wakes.attempts.quarantine(second.wake_signal_id, ledger_corrupt_decision(), now=10.0)
    assert responsibility_report(store) == ([], None)
    assert store.wakes.attempts.replay(second.wake_signal_id, now=11.0).ok
    rows, error = responsibility_report(store)
    assert error is None and [row["wake_signal_id"] for row in rows] == [second.wake_signal_id]
    third = responsibility_raise(store)
    assert third.wake_signal_id != first.wake_signal_id
    rows, error = responsibility_report(store)
    assert error is None and {row["wake_signal_id"] for row in rows} == {second.wake_signal_id, third.wake_signal_id}


# LLM: 在prepared提交后模拟安装失败；空receipt绝不能解释为任务无责任。
# 函数用途: 证明崩溃重试沿冻结信号恢复而不产生第二责任。
def test_store_responsibility_prepared_retry(tmp_path, monkeypatch):
    store = responsibility_store(tmp_path)
    install = publication_module._install

    def interrupted(*args, **kwargs):
        raise OSError("simulated I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(publication_module, "_install", interrupted)
        with pytest.raises(OSError, match="simulated I/O error"):
            responsibility_raise(store)
    assert store.wakes.delivery_receipt("thread-responsibility", "dispatch") == ""
    rows, _error = responsibility_report(store)
    assert len(rows) == 1 and rows[0]["phase"] == "prepared"
    frozen_id = rows[0]["wake_signal_id"]
    assert publication_module._install is install
    retried = responsibility_raise(store, summary="new request cannot replace frozen content")
    assert retried.wake_signal_id == frozen_id and retried.summary == ""
    rows, error = responsibility_report(store)
    assert error is None and [row["wake_signal_id"] for row in rows] == [frozen_id]


# LLM: 只读打开不能建目录或修账；legacy没有覆盖证明，即使目标无行也必须unknown。
# 函数用途: 覆盖未初始化、旧数据显式重建及不扫描查询的读取上界。
def test_store_responsibility_legacy_rebuild_and_readonly(tmp_path, monkeypatch):
    missing = tmp_path / "missing"
    readonly = ConversationStore(missing, initialize=False)
    assert responsibility_report(readonly)[1] is not None
    assert not missing.exists()
    store = responsibility_store(tmp_path)
    for number in range(40):
        signal = responsibility_raise(store, f"history-{number}", task=f"stask-old-{number}")
        store.wakes.mark_handled(signal.wake_signal_id)
    legacy = WakeSignal("wake-legacy", "thread-responsibility", reason="session_task",
        dedupe_key="session_task:stask-responsibility:old-resume", metadata={"session_task_id": "stask-responsibility"})
    store.storage.wake_signal_path(legacy).write_text(json.dumps(legacy.to_dict()), encoding="utf-8")
    index = store.storage.wake_queue_dir / "task_responsibility.sqlite3"
    if index.exists():
        index.unlink()
    assert responsibility_report(store)[1] is not None
    assert not index.exists(), "query must not rebuild legacy coverage"
    store.wakes.recover_task_responsibility_index()
    before = {path.relative_to(store.storage.root): path.read_bytes()
        for path in store.storage.root.rglob("*") if path.is_file()}
    opened = ConversationStore(store.storage.root, initialize=False)
    reads, original = [], Path.read_text

    def counted(path, *args, **kwargs):
        reads.append(path)
        return original(path, *args, **kwargs)

    def no_scan(*args, **kwargs):
        raise AssertionError("task query must not scan queue or history")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", counted)
        patch.setattr(Path, "glob", no_scan)
        patch.setattr(Path, "rglob", no_scan)
        patch.setattr(Path, "iterdir", no_scan)
        rows, error = responsibility_report(opened)
        assert error is None and [row["wake_signal_id"] for row in rows] == [legacy.wake_signal_id]
        assert responsibility_report(opened, "stask-unseen") == ([], None)
    assert len(reads) <= 6, reads
    after = {path.relative_to(store.storage.root): path.read_bytes()
        for path in store.storage.root.rglob("*") if path.is_file()}
    assert after == before


# LLM: 缺canonical、坏canonical、坏索引均是unknown，而非可重发的空责任。
# 函数用途: 覆盖派生与权威损坏的fail-closed边界。
@pytest.mark.parametrize("damage", ["missing-index", "corrupt-index", "missing-wake", "corrupt-wake", "missing-publication"])
def test_store_responsibility_missing_and_corrupt_are_unknown(tmp_path, damage):
    store = responsibility_store(tmp_path)
    signal = responsibility_raise(store)
    index = store.storage.wake_queue_dir / "task_responsibility.sqlite3"
    if damage == "missing-index":
        index.unlink(missing_ok=True)
    elif damage == "corrupt-index":
        index.write_bytes(b"invalid sqlite")
    elif damage == "missing-wake":
        store.storage.wake_signal_path(signal).unlink()
    elif damage == "corrupt-wake":
        store.storage.wake_signal_path(signal).write_text("{", encoding="utf-8")
    else:
        store.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key).unlink()
    assert responsibility_report(store)[1] is not None


# LLM: 两producer由Event强制检查→发布交错；锁内报告和raise的重入必须有界结束。
# 函数用途: 证明同task只建立一个恢复责任，非阻塞争用在提交前拒绝。
def test_store_responsibility_two_producers_reentrant_guard(tmp_path):
    store = responsibility_store(tmp_path)
    checked, competitor_started, release = Event(), Event(), Event()

    def first():
        with store.wakes.task_responsibility_guard("thread-responsibility", "stask-responsibility"):
            assert responsibility_report(store) == ([], None)
            checked.set()
            assert release.wait(5)
            return responsibility_raise(store, "resume-first").wake_signal_id

    def second():
        competitor_started.set()
        with store.wakes.task_responsibility_guard("thread-responsibility", "stask-responsibility"):
            rows, error = responsibility_report(store)
            assert error is None
            return rows or [responsibility_raise(store, "resume-second")]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first)
        try:
            assert checked.wait(5)
            second_future = pool.submit(second)
            assert competitor_started.wait(5)
            with pytest.raises(BlockingIOError):
                with store.wakes.task_responsibility_guard("thread-responsibility", "stask-responsibility", blocking=False):
                    pass
        finally:
            release.set()
        identity = first_future.result(timeout=10)
        second_future.result(timeout=10)
    rows, error = responsibility_report(store)
    assert error is None and [row["wake_signal_id"] for row in rows] == [identity]
