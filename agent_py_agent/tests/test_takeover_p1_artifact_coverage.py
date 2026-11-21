"""验证大索引投影的原 JSONL 证据边界。"""
from __future__ import annotations

import json
import os
import time

from agent_py_agent.agent.memory_archive import tool_output_externalizer as writer
from agent_py_agent.agent.memory_archive.artifact import reader
from agent_py_agent.agent.memory_archive.artifact.offset_index import (
    ArtifactOffsetIndexes,
    tolerant_json,
)


def _fixture(tmp_path, monkeypatch):
    indexes = ArtifactOffsetIndexes(reader._INDEX_LITERAL_FIELDS, tolerant_json)
    monkeypatch.setattr(reader, "_ARTIFACT_OFFSETS", indexes)
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 100)
    monkeypatch.setattr(writer, "ARTIFACT_OFFSET_MIN_BYTES", 100)
    source = tmp_path / "blobs/tool_outputs/index.jsonl"
    return indexes, source


def _write(root, call):
    return writer.externalize_tool_output_record(writer.ExternalizeToolOutputRequest(
        root=root, tool="read_file", call_id=call, output=f"body-{call}", ok=True,
        run_id="current-run", request_id="original-request", conversation_request_id="original-request",
        attempt_id="attempt-1", turn_id="turn-1", force_externalize=True,
    ))


def _read(root, ref):
    return reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
        root, ref, run_id="current-run", scope_mode="current_run",
    ))


def _ready(indexes, root, source, result):
    assert result["ok"]
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if indexes.ready((str(root), str(source))):
            return
        time.sleep(.01)
    raise AssertionError("stable index generation was not published")


def test_writer_append_projects_only_new_bytes(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    old_size = source.stat().st_size
    second = _write(tmp_path, "second")
    third = _write(tmp_path, "third")
    scans = []
    original_scan = indexes._scan

    def record_scan(handle, version):
        scans.append(version)
        return original_scan(handle, version)

    monkeypatch.setattr(indexes, "_scan", record_scan)
    _ready(indexes, tmp_path, source, _read(tmp_path, third["scoped_call_id"]))
    assert _read(tmp_path, second["scoped_call_id"])["content"] == "body-second"
    assert _read(tmp_path, first["scoped_call_id"])["content"] == "body-first"
    assert not scans
    witness = source.with_name(writer.ARTIFACT_OFFSET_APPEND_WITNESS_FILE)
    links = json.loads(witness.read_bytes())
    assert links[0][0][2] == old_size
    assert witness.stat().st_mode & 0o777 == 0o600


def test_bypass_edit_plus_writer_append_cannot_preserve_old_negative(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    other = first["scoped_call_id"].replace("first", "other")
    assert _read(tmp_path, other)["error_code"] == "artifact_not_registered"
    original = source.stat()
    source.write_bytes(source.read_bytes().replace(first["scoped_call_id"].encode(), other.encode()))
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert source.stat().st_ino == original.st_ino
    _write(tmp_path, "third")
    _ready(indexes, tmp_path, source, _read(tmp_path, other))
    assert _read(tmp_path, first["scoped_call_id"])["error_code"] == "artifact_not_registered"


def test_digest_mismatch_rewinds_authenticated_fd_before_legacy_decode(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    table = indexes._tables[(str(tmp_path), str(source))]
    table.digests[0] ^= 0xFF
    assert _read(tmp_path, first["scoped_call_id"])["content"] == "body-first"
