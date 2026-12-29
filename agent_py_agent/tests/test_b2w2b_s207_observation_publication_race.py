"""#207 R1: sibling wake+observation publications on one parent thread.

Two subagents of the same parent finish together. Each completion publishes a
keyed wake plus its paired observation into the parent's observation ledger
(``WakeStore.append_observation``). Every ledger writer appends whole rows under
the ledger's writer lock; the paired-observation lookup in the publisher used to
read the ledger without that lock and declared the sibling's in-flight row a
corrupt ledger (``DataCorruptionError``). The interleaving is forced with events
at the real append seam: no sleeps, no timing assumptions.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.runtime_errors import DataCorruptionError, runtime_error_report

# 只用作卡死保护的等待上限（秒）；正确实现里每个等待都由事件立即放行。
_SAFETY_WAIT_SECONDS = 30


# 函数用途: 在临时目录建立父会话存储和线程，不触碰真实 owner。
def _parent(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "internal",
        "channel_conversation_id": "parent", "channel_user_id": "owner",
    })
    return store, thread


# 函数用途: 生成与子代理终态通知同形的配对观察与带键唤醒请求。
def _completion(thread_id: str, child: str) -> tuple[dict, dict]:
    observation = {
        "thread_id": thread_id, "event_type": "subagent_runner_finished",
        "summary": f"child {child} finished " + "x" * 3000, "source_agent_id": child,
        "parent_agent_id": "root-1", "root_task_id": "root-1", "requires_main_agent": True,
        "metadata": {"task_id": child},
    }
    wake = {
        "thread_id": thread_id, "reason": "subagent_runner_finished", "source_agent_id": child,
        "parent_agent_id": "root-1", "root_task_id": "root-1",
        "dedupe_key": f"subagent-finished:{child}:DONE:attempt-1", "retain_handled": True,
        "metadata": {"task_id": child, "status": "DONE"},
    }
    return observation, wake


# 函数用途: 读取观察账中的完整行，供断言每个兄弟完成都恰好一行。
def _ledger_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().decode("utf-8").splitlines() if line.strip()]


# 函数用途: 兄弟子代理同时完成时，后到的配对发布等在观察账写锁上，不把在途半行误判为坏账，两行各落一次。
def test_sibling_publication_waits_for_in_flight_observation_append(tmp_path, monkeypatch):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    half_written, release = threading.Event(), threading.Event()
    sibling_progress = threading.Event()
    writer: dict[str, int] = {}
    outcome: dict[str, object] = {}
    original_append = json_io._append_private_unlocked

    # 只让发布者 A 的这一行分两半落盘：前半写入后停在原写锁内，等测试放行再写后半（含行尾 LF）。
    def split_append(path, content, *, deadline, newline, verify=None):
        if Path(path) != ledger or threading.get_ident() != writer.get("a"):
            return original_append(path, content, deadline=deadline, newline=newline, verify=verify)
        data = content.encode("utf-8")
        cut = len(data) // 2
        with open(path, "ab") as handle:
            handle.write(data[:cut])
        half_written.set()
        assert release.wait(_SAFETY_WAIT_SECONDS)
        with open(path, "ab") as handle:
            handle.write(data[cut:])
        return None

    monkeypatch.setattr(json_io, "_append_private_unlocked", split_append)
    real_lock = getattr(publication, "locked_json_path", None)

    # 修复后发布者 B 会在观察账写锁上排队：入队前报告进度，测试据此放行 A，不靠睡眠猜时序。
    def observed_lock(path, **options):
        if Path(path) == ledger and threading.get_ident() == writer.get("b"):
            sibling_progress.set()
        return real_lock(path, **options)

    if real_lock is not None:
        monkeypatch.setattr(publication, "locked_json_path", observed_lock)

    def publish_a():
        writer["a"] = threading.get_ident()
        outcome["a"] = store.wakes.append_observation(*_completion(thread.thread_id, "child-a"))

    def publish_b():
        writer["b"] = threading.get_ident()
        try:
            outcome["b"] = store.wakes.append_observation(*_completion(thread.thread_id, "child-b"))
        except BaseException as exc:  # noqa: BLE001 - 由主线程断言具体失败
            outcome["b_error"] = exc
        finally:
            sibling_progress.set()

    first = threading.Thread(target=publish_a)
    first.start()
    assert half_written.wait(_SAFETY_WAIT_SECONDS)
    second = threading.Thread(target=publish_b)
    second.start()
    assert sibling_progress.wait(_SAFETY_WAIT_SECONDS)
    release.set()
    first.join(_SAFETY_WAIT_SECONDS)
    second.join(_SAFETY_WAIT_SECONDS)
    assert not first.is_alive() and not second.is_alive()

    error = outcome.get("b_error")
    assert error is None, f"sibling publication failed: {type(error).__name__}: {error}"
    rows = _ledger_rows(ledger)
    assert sorted(row["source_agent_id"] for row in rows) == ["child-a", "child-b"]
    for child in ("child-a", "child-b"):
        record = json.loads(store.storage.wake_dedupe_path(
            thread.thread_id, f"subagent-finished:{child}:DONE:attempt-1").read_text(encoding="utf-8"))
        assert record["phase"] == "published"
        signal = publication.published_signal(
            store.storage, thread.thread_id, f"subagent-finished:{child}:DONE:attempt-1")
        assert signal is not None and signal.status == "pending"


# 函数用途: 写者崩溃留下的半行在写锁内按原封口协议留档并截回，随后的配对发布照常落一行，而不是把残尾当坏账卡住。
def test_crash_torn_observation_tail_is_sealed_before_the_paired_lookup(tmp_path):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    store.wakes.append_observation(*_completion(thread.thread_id, "child-a"))
    # 被杀死的写者只写出了半行（没有行尾 LF）；之后再无在途写者。
    torn = b'{"observation_id": "obs-crashed", "summary": "half'
    with open(ledger, "ab") as handle:
        handle.write(torn)

    store.wakes.append_observation(*_completion(thread.thread_id, "child-b"))

    assert [row["source_agent_id"] for row in _ledger_rows(ledger)] == ["child-a", "child-b"]
    kept = sorted(ledger.parent.glob(f".{ledger.name}.torn-*"))
    assert len(kept) == 1 and kept[0].read_bytes() == torn
    record = json.loads(store.storage.wake_dedupe_path(
        thread.thread_id, "subagent-finished:child-b:DONE:attempt-1").read_text(encoding="utf-8"))
    assert record["phase"] == "published"


# 函数用途: 无在途写者时持锁读到的坏行仍按真实损坏拒绝，不追加不跳过，并给出记录族、不变量与线程键。
def test_damaged_observation_row_still_fails_closed_with_named_record_family(tmp_path):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    store.wakes.append_observation(*_completion(thread.thread_id, "child-a"))
    # 一行完整但损坏的记录：无在途写者，持写锁读到的坏行是真实损坏，不能被当成空账或跳过。
    with open(ledger, "ab") as handle:
        handle.write(b'{"observation_id": "obs-damaged", \n')
    before = ledger.read_bytes()

    with pytest.raises(DataCorruptionError) as caught:
        store.wakes.append_observation(*_completion(thread.thread_id, "child-b"))

    assert str(caught.value) == "wake publication observation ledger is unreadable"
    assert ledger.read_bytes() == before
    detail = runtime_error_report(caught.value, context="subagent_runner_completion_wake.notify_parent")["corruption"]
    assert detail == {
        "record_family": "conversation.observations",
        "invariant": "complete_jsonl_rows_under_writer_lock",
        "record_key": f"thread:{thread.thread_id}",
        "raise_site": "agent.conversation.store_wake_publication._find_observation_unlocked",
    }
