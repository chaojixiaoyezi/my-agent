"""在普通展示入口重放合成消息，逐个记录实际定位与读调用；不使用网关。"""
import hashlib
import json
import os
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.conversation import message_replay


def _snapshot(path, texts, selection):
    offset, chunks, addresses = 0, [], []
    for index, text in enumerate(texts):
        row = {"message_id": f"m{index}", "thread_id": "test-talk", "role": "user",
               "content": text, "created_at": 1, "metadata": {}}
        raw = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        chunks.append(raw)
        addresses.append(message_replay.MessageRowAddress(offset, len(raw), hashlib.sha256(raw).digest()))
        offset += len(raw)
    path.write_bytes(b"".join(chunks))
    info = path.stat()
    return message_replay.MessageSnapshotRows(
        path, "test-talk", offset, (info.st_dev, info.st_ino), tuple(addresses[i] for i in selection))


@pytest.mark.parametrize("long_gap", [False, True], ids=["one-block-nonzero", "reverse-across-blocks"])
def test_snapshot_reads_once_per_block(tmp_path, monkeypatch, long_gap):
    texts = ("前缀", "甲", "x" * message_replay._REPLAY_BUFFER_MAX_BYTES if long_gap else "间隔", "乙")
    selection = (3, 1) if long_gap else (1, 3)
    rows = _snapshot(tmp_path / "messages.jsonl", texts, selection)
    calls = {}
    for name in ("lseek", "read", "pread"):
        if hasattr(os, name):
            calls[name] = Mock(wraps=getattr(os, name))
            monkeypatch.setattr(os, name, calls[name])

    actual = [(row.message_id, row.content) for row in rows]
    assert actual == [(f"m{i}", texts[i]) for i in selection]
    first, last = sorted(address.offset for address in rows.addresses)
    expected_offsets = [first, rows.through - 1, last, first] if long_gap else [first]
    expected_lengths = [min(rows.through - offset, message_replay._REPLAY_BUFFER_MAX_BYTES)
                        for offset in expected_offsets]
    counts = {name: call.call_count for name, call in calls.items()}
    if "pread" in calls:
        assert counts == {"lseek": 0, "read": 0, "pread": len(expected_offsets)}
        args = [call.args for call in calls["pread"].call_args_list]
        assert len({fd for fd, _, _ in args}) == 1
        assert [(at, n) for _, n, at in args] == list(zip(expected_offsets, expected_lengths))
    else:
        assert counts == {"lseek": len(expected_offsets), "read": len(expected_offsets)}
        assert [call.args[1] for call in calls["lseek"].call_args_list] == expected_offsets
        assert [call.args[1] for call in calls["read"].call_args_list] == expected_lengths
