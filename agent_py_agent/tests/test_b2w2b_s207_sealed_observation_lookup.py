"""#207 R4: the paired-observation lookup must see rows the ordinary writer sealed.

The ordinary observation writer moves the acknowledged prefix of a thread's
observation ledger into immutable archive segments at its size threshold.
Wake publication looked for its frozen observation only in the active file, so:
a retry after a seal appended a second copy of the same observation, and a
legacy v1 receipt whose observation had been sealed was reported as
``DataCorruptionError("legacy wake receipt has no complete paired observation")``.
The seals here are the production ``ObservationStore.append`` seal (a small
threshold keeps the files small; the protocol is the same as the 8 MiB default).
The lookup is bounded by the sealed frontier recorded when the publication was
prepared, and that bound is applied before archive availability is checked: an
unrelated missing older segment must not stop a new pair, and a new pair with
no segment sealed since preparation touches no historical segment at all.

#207 R5: the paired install also appended without first finishing a prepared
seal, which every ordinary observation writer does. After a seal interrupted
between its prepared manifest and its final publish, that append made the
recovery step reject an intact ledger as corrupt on every later write and read.
"""
from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import ConversationStore, thread_ledger_segments
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.thread_ledger_segments import (
    archive_dir_for,
    read_manifest_header,
    seal_if_due,
)
from agent_py_agent.agent.runtime_errors import DataCorruptionError, RecoverableRuntimeError
from agent_py_agent.tests.support.conversation_fixtures import segment_paths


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
        "summary": f"child {child} finished", "source_agent_id": child,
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


# 函数用途: 普通写者追加一条状态观察，并在它到达阈值时把已确认前缀封存进下一个 archive 段。
def _append_and_seal(store, thread_id: str, summary: str):
    ledger = store.storage.observation_path(thread_id)
    return store.observations.append({"thread_id": thread_id, "event_type": "status", "summary": summary},
                                     max_bytes=ledger.stat().st_size)


# 函数用途: 统计某个观察 ID 在活动账和各封存段里的行数，按文件名汇总。
def _locations(ledger: Path, observation_id: str) -> dict[str, int]:
    found = {}
    for source in [*segment_paths(archive_dir_for(ledger)), ledger]:
        if source.exists():
            hits = sum(json.loads(line).get("observation_id") == observation_id
                       for line in source.read_bytes().decode("utf-8").splitlines() if line.strip())
            if hits:
                found[source.name] = hits
    return found


# 函数用途: 让配对发布的最后一次回执写失败一次，留下 prepared 回执和已追加的原观察。
def _publish_with_failed_receipt(store, monkeypatch, observation: dict, wake: dict) -> dict:
    receipt = store.storage.wake_dedupe_path(wake["thread_id"], wake["dedupe_key"])
    real_write = publication.write_private_json_file_atomic_unlocked

    def fail_published(path, payload, *args, **kwargs):
        if Path(path) == receipt and payload.get("phase") == "published":
            raise OSError(errno.EIO, "receipt write failed once")
        return real_write(path, payload, *args, **kwargs)

    monkeypatch.setattr(publication, "write_private_json_file_atomic_unlocked", fail_published)
    with pytest.raises(OSError):
        store.wakes.append_observation(observation, wake)
    monkeypatch.setattr(publication, "write_private_json_file_atomic_unlocked", real_write)
    frozen = json.loads(receipt.read_text(encoding="utf-8"))
    assert frozen["phase"] == "prepared"
    return frozen


# 函数用途: 回执写失败后原观察被确认并封存，重启后的重试只查准备之后的新段，找回原行而不追加第二份。
def test_retry_after_seal_finds_the_sealed_observation_instead_of_appending_a_copy(tmp_path, monkeypatch):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    older = store.observations.append({"thread_id": thread.thread_id, "event_type": "status",
                                       "summary": "older acknowledged history"})
    store.observations.mark_handled([older.observation_id], now=6.0)
    tail = _append_and_seal(store, thread.thread_id, "older tail")
    store.observations.mark_handled([tail.observation_id], now=8.0)
    assert [path.name for path in segment_paths(archive_dir_for(ledger))] == ["seg-000001.jsonl"]

    observation, wake = _completion(thread.thread_id, "child-a")
    frozen = _publish_with_failed_receipt(store, monkeypatch, observation, wake)
    observation_id = frozen["observation"]["observation_id"]
    store.observations.mark_handled([observation_id], now=25.0)
    _append_and_seal(store, thread.thread_id, "next independent observation")
    assert _locations(ledger, observation_id) == {"seg-000002.jsonl": 1}

    opened = []
    real_open = getattr(publication, "open_readonly_file_beneath", None)

    # 记录发布查找打开了哪些封存段；没有这道查找的旧实现从不调用它。
    def spy_open(directory, parts, *args, **kwargs):
        opened.append(parts[-1])
        return real_open(directory, parts, *args, **kwargs)

    monkeypatch.setattr(publication, "open_readonly_file_beneath", spy_open, raising=False)
    restarted = ConversationStore(store.storage.root)
    returned, signal = restarted.wakes.append_observation(observation, wake)

    assert returned.observation_id == observation_id and signal.observation_id == observation_id
    assert _locations(ledger, observation_id) == {"seg-000002.jsonl": 1}
    rows, errors = restarted.observations.recent_report(thread.thread_id, limit=0)
    assert errors == [] and sum(row.observation_id == observation_id for row in rows) == 1
    record = json.loads(restarted.storage.wake_dedupe_path(thread.thread_id, wake["dedupe_key"]).read_text())
    assert record["phase"] == "published" and record["observation_sealed_through_seq"] == 1
    # 有界：准备时已封存到段 1，只读之后的新段 2，不扫描更早的历史段。
    assert opened == ["seg-000002.jsonl"]


# 函数用途: 旧版 v1 回执的配对观察被确认并封存（部分前缀或整份活动账）后，新版再次发布在封存段找回原行并迁移到 v2。
@pytest.mark.parametrize("seal", ["acknowledged_prefix", "whole_ledger"])
def test_legacy_receipt_migrates_when_its_observation_was_sealed(tmp_path, seal):
    store, thread = _parent(tmp_path)
    observation, wake = _completion(thread.thread_id, "child-a")
    original, signal = store.wakes.append_observation(observation, wake)
    receipt = store.storage.wake_dedupe_path(thread.thread_id, wake["dedupe_key"])
    # 旧写者（wake_dedupe.v1）落盘的回执只有这五个字段；信号与观察行同形。
    receipt.write_text(json.dumps({"schema_version": "wake_dedupe.v1", "thread_id": signal.thread_id,
                                   "dedupe_key": signal.dedupe_key, "wake_signal_id": signal.wake_signal_id,
                                   "updated_at": signal.created_at}), encoding="utf-8")
    ledger = store.storage.observation_path(thread.thread_id)
    store.observations.mark_handled([original.observation_id], now=25.0)
    if seal == "acknowledged_prefix":
        _append_and_seal(store, thread.thread_id, "next independent observation")
    else:
        with json_io.locked_json_path(ledger):
            assert seal_if_due(ledger, max_bytes=1) is not None
        assert not ledger.exists()
    assert _locations(ledger, original.observation_id) == {"seg-000001.jsonl": 1}

    restarted = ConversationStore(store.storage.root)
    returned, again = restarted.wakes.append_observation(observation, wake)

    assert again.wake_signal_id == signal.wake_signal_id and returned == original
    migrated = json.loads(receipt.read_text(encoding="utf-8"))
    assert migrated["schema_version"] == "wake_dedupe.v2" and migrated["phase"] == "published"
    assert migrated["migration"] == {"from_schema": "wake_dedupe.v1", "wake_signal_id": signal.wake_signal_id}
    assert _locations(ledger, original.observation_id) == {"seg-000001.jsonl": 1}


# 函数用途: 清单列出的封存段不见了即覆盖不完整：发布保持 prepared 并报可恢复错误，不追加副本，也不判坏账。
def test_missing_sealed_segment_keeps_publication_prepared_without_a_copy(tmp_path, monkeypatch):
    store, thread = _parent(tmp_path)
    observation, wake = _completion(thread.thread_id, "child-a")
    ledger = store.storage.observation_path(thread.thread_id)
    frozen = _publish_with_failed_receipt(store, monkeypatch, observation, wake)
    observation_id = frozen["observation"]["observation_id"]
    store.observations.mark_handled([observation_id], now=25.0)
    _append_and_seal(store, thread.thread_id, "next independent observation")
    (archive_dir_for(ledger) / "seg-000001.jsonl").unlink()
    before = ledger.read_bytes()

    with pytest.raises(RecoverableRuntimeError) as caught:
        ConversationStore(store.storage.root).wakes.append_observation(observation, wake)

    assert not isinstance(caught.value, DataCorruptionError)
    assert ledger.read_bytes() == before
    receipt = store.storage.wake_dedupe_path(thread.thread_id, wake["dedupe_key"])
    assert json.loads(receipt.read_text(encoding="utf-8"))["phase"] == "prepared"


# 函数用途: 让普通写者的一次封段在发布 prepared 清单后、指定步骤前失败一次，盘上状态与进程停在该步骤相同。
def _interrupt_seal(store, thread_id: str, monkeypatch, stage: str) -> None:
    seam = "_copy_prefix" if stage == "before_segment_copy" else "write_bytes_atomic_beneath"
    real = getattr(thread_ledger_segments, seam)
    faults = []

    # 只失败第一次；之后原样放行，恢复口仍走真实实现。
    def interrupted(*args, **kwargs):
        if not faults:
            faults.append(seam)
            raise OSError(errno.EIO, "seal interrupted once")
        return real(*args, **kwargs)

    monkeypatch.setattr(thread_ledger_segments, seam, interrupted)
    with pytest.raises(OSError):
        _append_and_seal(store, thread_id, "tail")
    assert faults == [seam]
    header = read_manifest_header(archive_dir_for(store.storage.observation_path(thread_id)))
    assert header is not None and header["pending"] is not None


# 函数用途: 封段中断留下 prepared 后，配对发布先按普通写者协议完成封段恢复再追加；之后的普通写读不把完好账本判坏。
@pytest.mark.parametrize("stage", ["before_segment_copy", "before_tail_rewrite"])
def test_paired_publish_after_an_interrupted_seal_keeps_the_ledger_recoverable(tmp_path, monkeypatch, stage):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    older = store.observations.append({"thread_id": thread.thread_id, "event_type": "status",
                                       "summary": "older acknowledged history"})
    store.observations.mark_handled([older.observation_id], now=6.0)
    _interrupt_seal(store, thread.thread_id, monkeypatch, stage)

    observation, wake = _completion(thread.thread_id, "child-a")
    linked, signal = store.wakes.append_observation(observation, wake)
    store.observations.append({"thread_id": thread.thread_id, "event_type": "status", "summary": "after"})

    rows, errors = store.observations.recent_report(thread.thread_id, limit=0)
    assert errors == []
    assert [row.summary for row in rows] == ["older acknowledged history", "tail", observation["summary"], "after"]
    assert signal.observation_id == linked.observation_id
    assert _locations(ledger, linked.observation_id) == {ledger.name: 1}
    assert read_manifest_header(archive_dir_for(ledger))["pending"] is None


# 函数用途: 经生产追加、确认与阈值封段路径造出指定数量的封存段；活动账最后只留一条已确认的尾行。
def _sealed_history(store, thread_id: str, segments: int) -> Path:
    for index in range(segments):
        older = store.observations.append({"thread_id": thread_id, "event_type": "status",
                                           "summary": f"acknowledged history {index}"})
        store.observations.mark_handled([older.observation_id], now=6.0 + index)
        tail = _append_and_seal(store, thread_id, f"tail {index}")
        store.observations.mark_handled([tail.observation_id], now=7.0 + index)
    directory = archive_dir_for(store.storage.observation_path(thread_id))
    assert [path.name for path in segment_paths(directory)] == [
        f"seg-{sequence:06d}.jsonl" for sequence in range(1, segments + 1)]
    return directory


# 函数用途: 分别在段的 stat 接缝与发布查找的打开接缝上记录碰到的历史段文件名（按调用计数，不靠计时）。
def _record_segment_access(monkeypatch, directory: Path) -> tuple[list[str], list[str]]:
    stats, opens = [], []
    real_stamp = thread_ledger_segments.file_stamp
    real_open = getattr(publication, "open_readonly_file_beneath", None)

    # 清单读取逐段 stat 走这里。
    def counted_stamp(path, *args, **kwargs):
        if Path(path).parent == directory and Path(path).name.startswith("seg-"):
            stats.append(Path(path).name)
        return real_stamp(path, *args, **kwargs)

    # 发布查找逐段打开走这里。
    def counted_open(base, parts, *args, **kwargs):
        if Path(base) == directory and parts[-1].startswith("seg-"):
            opens.append(parts[-1])
        return real_open(base, parts, *args, **kwargs)

    monkeypatch.setattr(thread_ledger_segments, "file_stamp", counted_stamp)
    monkeypatch.setattr(publication, "open_readonly_file_beneath", counted_open, raising=False)
    return stats, opens


# 函数用途: 准备之后没有新封存段时，新配对不碰任何历史段；与本次发布无关的旧段缺失或旧格式清单也不能卡住新配对。
#   旧格式清单没有固定首行，写者协议的 recover_pending 照旧走完整恢复口（与每次普通观察追加相同）会 stat 各段，
#   所以该情形只断言查找不打开任何历史段。
@pytest.mark.parametrize("history", ["healthy", "oldest_segment_missing", "manifest_without_header_line"])
def test_new_pairs_publish_without_touching_older_segments(tmp_path, monkeypatch, history):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    directory = _sealed_history(store, thread.thread_id, 3)
    if history == "oldest_segment_missing":
        (directory / "seg-000001.jsonl").rename(tmp_path / "saved-older-copy")
    elif history == "manifest_without_header_line":
        manifest = directory / "manifest.json"
        manifest.write_text(json.dumps(json.loads(manifest.read_text(encoding="utf-8"))), encoding="utf-8")
        assert read_manifest_header(directory) is None
    stats, opens = _record_segment_access(monkeypatch, directory)

    published = []
    for child in ("child-a", "child-b"):
        observation, wake = _completion(thread.thread_id, child)
        linked, signal = store.wakes.append_observation(observation, wake)
        record = json.loads(store.storage.wake_dedupe_path(thread.thread_id, wake["dedupe_key"]).read_text())
        published.append((linked.observation_id, signal.observation_id, record["phase"],
                          record["observation_sealed_through_seq"]))
    assert opens == []
    if history != "manifest_without_header_line":
        assert stats == []
    monkeypatch.undo()

    for linked_id, signal_id, phase, bound in published:
        assert signal_id == linked_id and phase == "published" and bound == 3
        assert _locations(ledger, linked_id) == {ledger.name: 1}


# 函数用途: 真实重试只要求准备之后的合格段都在：原行封在段 3，准备前就有的段 1 缺失也照样找回原行、只打开段 3。
def test_retry_needs_only_segments_sealed_after_preparation(tmp_path, monkeypatch):
    store, thread = _parent(tmp_path)
    ledger = store.storage.observation_path(thread.thread_id)
    directory = _sealed_history(store, thread.thread_id, 2)
    observation, wake = _completion(thread.thread_id, "child-a")
    frozen = _publish_with_failed_receipt(store, monkeypatch, observation, wake)
    observation_id = frozen["observation"]["observation_id"]
    assert frozen["observation_sealed_through_seq"] == 2
    store.observations.mark_handled([observation_id], now=25.0)
    _append_and_seal(store, thread.thread_id, "next")
    assert _locations(ledger, observation_id) == {"seg-000003.jsonl": 1}
    (directory / "seg-000001.jsonl").rename(tmp_path / "saved-older-copy")
    stats, opens = _record_segment_access(monkeypatch, directory)

    returned, signal = ConversationStore(store.storage.root).wakes.append_observation(observation, wake)
    assert stats == [] and opens == ["seg-000003.jsonl"]
    monkeypatch.undo()

    assert returned.observation_id == observation_id and signal.observation_id == observation_id
    assert _locations(ledger, observation_id) == {"seg-000003.jsonl": 1}
    record = json.loads(store.storage.wake_dedupe_path(thread.thread_id, wake["dedupe_key"]).read_text())
    assert record["phase"] == "published"
