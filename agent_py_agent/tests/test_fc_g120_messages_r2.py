"""仅临时会话的历史快照，计量真实读口。"""
import hashlib
import json
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import ConversationStore, message_scan, store_messages
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex
from agent_py_agent.tests.support.curator_scan_cases import encode_row, observe_reads


@pytest.fixture
def segmented_history(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    path = store.storage.message_path("thread-history")
    path.parent.mkdir(parents=True, exist_ok=True)
    old = MessageLogEntry("old", path.stem, "user", "最早的消息")
    end = MessageLogEntry("end", path.stem, "assistant", "最新的消息🙂")
    displays = [MessageLogEntry(f"progress-{i}", path.stem, "display", f"第{i}条展示") for i in range(40)]
    cold = b"".join(encode_row(row.to_dict()) for row in [old, *displays[:22]])
    hot = b"".join(encode_row(row.to_dict()) for row in [*displays[22:], end])
    path.write_bytes(hot)

    archive = path.parent / "archive" / path.stem
    archive.mkdir(parents=True)
    (archive / "seg-00000000000000000001.jsonl").write_bytes(cold)
    index = ImmutableJsonIndex(path.parent, ("archive", path.stem, "index"))
    root = index.put(None, "segment:1", {
        "start": 0, "end": len(cold), "sha256": hashlib.sha256(cold).hexdigest(),
    })
    stamp = path.stat()
    manifest = {
        "schema": "conversation_transcript_segments.v1",
        "thread_id": path.stem,
        "hot_base": len(cold),
        "segment_count": 1,
        "cold_message_count": 1,
        "index": root,
        "hot_identity": [stamp.st_dev, stamp.st_ino],
    }
    path.with_suffix(".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return store, path, [old, end]


@pytest.mark.parametrize("projection", [False, True])
def test_recent_segmented_history_uses_one_open_snapshot(segmented_history, monkeypatch, projection):
    store, path, expected = segmented_history
    counts = observe_reads(monkeypatch, [path])
    with patch.object(store_messages, "transcript_manifest", wraps=store_messages.transcript_manifest) as dispatch:
        with patch.object(message_scan, "transcript_manifest", wraps=message_scan.transcript_manifest) as manifests:
            if projection:
                found, errors = store.messages.recent_projection_report(path.stem, limit=2, project=lambda row: row)
                found.reverse()
            else:
                found, errors = store.messages.recent_report(path.stem, limit=2)
    assert (found, errors) == (expected, [])
    assert counts.opens == [str(path)]
    dispatch.assert_called_once_with(path)
    assert manifests.call_count == 2
