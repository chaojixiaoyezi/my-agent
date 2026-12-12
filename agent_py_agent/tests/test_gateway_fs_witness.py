"""验证追加凭据的定长覆盖、短写与可移植路径。"""

from __future__ import annotations

import json
import os

import pytest

from agent_py_agent.agent.gateway_parts import progress_reader, stream_writer


@pytest.mark.skipif(not hasattr(os, "pwrite"), reason="平台没有 pwrite")
def test_chunk_witness_short_writes_keep_generation(tmp_path, monkeypatch):
    path = tmp_path / "chunk.jsonl"
    lock = tmp_path / "chunk.jsonl.lock"
    lock.write_bytes(b"!" + b" " * 1024)
    offsets = []
    pwrite = os.pwrite

    def limited(fd, data, offset):
        offsets.append(offset)
        return pwrite(fd, data[:128], offset)

    monkeypatch.setattr(os, "pwrite", limited)
    generation = None
    for text in ("一", "二"):
        stream_writer.write_chunk_event(path, {"kind": "model_delta", "text": text})
        stamp = stream_writer._chunk_stamp_for_append(path)
        current = progress_reader.progress_append_generation(path, stamp)
        assert current and (generation is None or current == generation)
        generation = current
        assert lock.read_bytes() == b"!" + progress_reader.progress_append_witness_bytes(current, stamp)
    assert offsets == [1, 129, 257, 385] * 2
    assert [json.loads(line)["text"] for line in path.read_bytes().splitlines()] == ["一", "二"]


@pytest.mark.skipif(not hasattr(os, "pwrite"), reason="平台没有 pwrite")
def test_unwritten_witness_does_not_lose_chunk_or_retry_forever(tmp_path, monkeypatch):
    path = tmp_path / "chunk.jsonl"
    calls = []

    def no_progress(fd, data, offset):
        calls.append(offset)
        assert len(calls) == 1
        return 0

    monkeypatch.setattr(os, "pwrite", no_progress)
    stream_writer.write_chunk_event(path, {"kind": "model_delta", "text": "ok"})
    assert calls == [1]
    assert json.loads(path.read_bytes())["text"] == "ok"
    assert progress_reader.progress_append_generation(path, stream_writer._chunk_stamp_for_append(path)) is None


def test_chunk_witness_portable_writer(tmp_path, monkeypatch):
    path = tmp_path / "chunk.jsonl"
    monkeypatch.delattr(os, "pwrite", raising=False)
    stream_writer.write_chunk_event(path, {"kind": "model_delta", "text": "ok"})
    stamp = stream_writer._chunk_stamp_for_append(path)
    assert progress_reader.progress_append_generation(path, stamp)
