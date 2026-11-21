"""验证大索引投影的原 JSONL 证据边界。"""
from __future__ import annotations

import json
import os
import time

import pytest

from agent_py_agent.agent.memory_archive import compact_tool_output_refs as compact
from agent_py_agent.agent.memory_archive import tool_output_externalizer as writer
from agent_py_agent.agent.memory_archive.artifact import reader
from agent_py_agent.agent.memory_archive.artifact.offset_index import (
    ArtifactOffsetIndexes,
    tolerant_json,
)


def _fixture(tmp_path, monkeypatch):
    indexes = ArtifactOffsetIndexes(
        reader._INDEX_LITERAL_FIELDS, tolerant_json,
        scope_fields=("conversation_request_id", "request_id", "run_id", "task_id"),
    )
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



def test_recovery_and_compact_read_verified_active_ref_window(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    before = _write(tmp_path, "before")
    bound = source.stat()
    active = _write(tmp_path, "active")
    _ready(indexes, tmp_path, source, _read(tmp_path, active["scoped_call_id"]))

    def reject_full_read(*_args, **_kwargs):
        raise AssertionError("the warm, verified generation must supply compact references")

    monkeypatch.setattr(compact, "iter_prescreened_tool_index_lines", reject_full_read)
    mark = [bound.st_dev, bound.st_ino, bound.st_size]
    refs = compact.tool_source_refs(
        tmp_path, {"conversation_request_id": "original-request"},
        index_paths=(source,), marks={str(source): mark},
    )
    assert [item["call_id"] for item in refs["tool_outputs"]] == ["active"]
    records = compact.carried_tool_call_records_for_requests(
        [compact.CarriedIndexSource(tmp_path, "owner")], ["original-request"],
    )
    assert [record["call_id"] for record in records.records] == ["before", "active"]
    assert not records.unreadable_sources
    assert _read(tmp_path, before["scoped_call_id"])["ok"]
    assert _read(tmp_path, active["scoped_call_id"])["ok"]


def test_hot_primary_hit_and_proven_miss_authenticate_index_once(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    opened = []
    original = reader._ArtifactIndexSource.open

    def observed(self, mode, **options):
        opened.append(self.path)
        return original(self, mode, **options)

    monkeypatch.setattr(reader._ArtifactIndexSource, "open", observed)
    assert _read(tmp_path, first["scoped_call_id"])["content"] == "body-first"
    assert opened == [source]
    opened.clear()
    assert _read(tmp_path, "current-run:absent")["error_code"] == "artifact_not_registered"
    assert opened == [source]


def test_warm_negative_hint_revalidates_after_source_discovery(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    original_discover = reader.tool_output_index_paths_for_lookup

    def discover(root):
        _write(tmp_path, "new")
        return original_discover(root)

    monkeypatch.setattr(reader, "tool_output_index_paths_for_lookup", discover)
    result = _read(tmp_path, "current-run:new")
    assert result["content"] == "body-new"


def test_cold_scoped_hit_reuses_verified_original_bytes(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    monkeypatch.setattr(indexes, "lookup", lambda *_args, **_kwargs: None)
    seen = []
    original = reader._ArtifactIndexSource.open

    def opened(self, mode, **options):
        seen.append(self.path)
        return original(self, mode, **options)

    monkeypatch.setattr(reader._ArtifactIndexSource, "open", opened)
    assert _read(tmp_path, first["scoped_call_id"])["content"] == "body-first"
    assert seen == [source]



def _requested(root, ref):
    return reader.ReadToolOutputArtifactRequest(root, ref, run_id="current-run", scope_mode="current_run")


@pytest.mark.parametrize("replacement", ["root", "parent", "index", "missing"])
def test_prepared_artifact_rechecks_current_directories_and_index(tmp_path, monkeypatch, replacement):
    root = tmp_path / "active"
    indexes, source = _fixture(root, monkeypatch)
    result = _write(root, "first")
    request = _requested(root, result["scoped_call_id"])
    _ready(indexes, root, source, _read(root, request.artifact_ref))
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None

    if replacement == "root":
        root.rename(tmp_path / "old_root")
        root.mkdir()
    elif replacement == "parent":
        # 即便恢复相同索引 inode，工具输出目录换代也要重新验证。
        old = source.parent.with_name("old_tool_outputs")
        source.parent.rename(old)
        source.parent.mkdir()
        (old / source.name).rename(source)
    elif replacement == "index":
        temporary = source.with_suffix(".next")
        temporary.write_text("{}\n", encoding="utf-8")
        temporary.replace(source)
    else:
        source.unlink()

    actual = reader.read_tool_output_artifact(request, prepared=prepared)
    assert not actual["ok"]
    expected = "artifact_missing" if replacement == "parent" else "artifact_not_registered"
    assert actual["error_code"] == expected


def test_prepared_absence_reopens_changed_primary_generation(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    request = _requested(tmp_path, "current-run:new")
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None
    assert prepared.record is None
    _write(tmp_path, "new")
    assert reader.read_tool_output_artifact(request, prepared=prepared)["content"] == "body-new"


def test_mid_read_parent_replacement_discards_parked_fd_contents(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    request = _requested(tmp_path, first["scoped_call_id"])
    _ready(indexes, tmp_path, source, _read(tmp_path, request.artifact_ref))
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None
    original = reader._openat_file
    parked_directory = source.parent.with_name("parked_tool_outputs")

    def move_parent(parent_fd, name, flags, mode):
        source.parent.rename(parked_directory)
        return original(parent_fd, name, flags, mode)

    monkeypatch.setattr(reader, "_openat_file", move_parent)
    result = reader.read_tool_output_artifact(request, prepared=prepared)
    assert result["error_code"] == "artifact_not_registered"
    assert not result["reads_artifact_body"]
