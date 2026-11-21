"""60-TUI 1.7 回归：大工具输出索引的字节偏移表——后台构建、尾部增量、替换/截断/同长改写/篡改检测、碰撞过滤。

现场：超过 16MiB 驻留上限的索引每次 read_artifact 都整文件预筛解码，400MB 级索引读取 p99 以秒计。
"""

from __future__ import annotations

import json
import os
import time
from functools import partial

import pytest

from agent_py_agent.agent.memory_archive.artifact import offset_index as oi
from agent_py_agent.agent.memory_archive.artifact import reader

FIELDS = reader._INDEX_LITERAL_FIELDS


def _rows(start, count):
    return [{"scoped_call_id": f"t:call-{index}", "call_id": f"call-{index}", "path": f"/blobs/{index}.json",
             "sha256": f"{index:064x}", "note": "x" * (index % 7)} for index in range(start, start + count)]


def _write(path, rows, mode="wb"):
    with open(path, mode) as handle:
        handle.write(b"".join(json.dumps(row).encode() + b"\n" for row in rows))


def _ready(indexes, key, path, ref):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with open(path, "rb") as handle:
            found = indexes.lookup(key, handle, ref, partial(open, path, "rb"))
        if found is not None:
            return found
        time.sleep(0.02)
    raise AssertionError("offset index never became ready")


def _lookup(indexes, key, path, ref):
    with open(path, "rb") as handle:
        return indexes.lookup(key, handle, ref, partial(open, path, "rb"))


def test_build_lookup_append_and_negative(tmp_path):
    path = tmp_path / "index.jsonl"
    _write(path, _rows(0, 200))
    indexes = oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json)
    key = ("root", str(path))
    assert _lookup(indexes, key, path, "t:call-5") is None, "首次查询只触发后台构建"
    rows, literals = _ready(indexes, key, path, "t:call-5")
    assert [row["call_id"] for row in rows] == ["call-5"] and list(literals) == ["t:call-5"]
    assert _lookup(indexes, key, path, "missing-ref") == ((), {})
    _write(path, _rows(200, 50), mode="ab")
    assert _lookup(indexes, key, path, "call-230") is None
    rows, _ = _ready(indexes, key, path, "call-230")
    assert [row["scoped_call_id"] for row in rows] == ["t:call-230"]
    with open(path, "ab") as handle:
        handle.write(b'{"call_id": "half')  # 写到一半的末行不计入
    assert _lookup(indexes, key, path, "half") is None
    assert _ready(indexes, key, path, "half") == ((), {})


@pytest.mark.parametrize("change", ["replace", "truncate", "same_size_rewrite", "tamper_keep_mtime"])
def test_replace_truncate_rewrite_and_tamper_force_rebuild(tmp_path, change):
    path = tmp_path / "index.jsonl"
    _write(path, _rows(0, 120))
    indexes = oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json)
    key = ("root", str(path))
    _ready(indexes, key, path, "call-3")
    info = path.stat()
    if change == "replace":
        _write(tmp_path / "new.jsonl", _rows(1000, 10))
        os.replace(tmp_path / "new.jsonl", path)
        ref, expected = "call-1003", ["call-1003"]
    elif change == "truncate":
        with open(path, "r+b") as handle:
            handle.truncate(info.st_size // 2)
        ref, expected = "call-3", ["call-3"]
    else:
        raw = path.read_bytes().replace(b'"call-3"', b'"call-X"', 1)
        path.write_bytes(raw)
        if change == "tamper_keep_mtime":
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        else:
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000))
        ref, expected = "call-X", ["call-X"]
    # 篡改保留长度与 mtime 时，命中行所在段的摘要核验拦下被改的行（不会返回篡改内容）。
    probe = "call-3" if change == "tamper_keep_mtime" else ref
    assert _lookup(indexes, key, path, probe) is None, "变化必须让偏移表失效并后台重建"
    rows, _ = _ready(indexes, key, path, ref)
    assert [row["call_id"] for row in rows] == expected


def test_changed_generation_revokes_negative_hits_immediately(tmp_path):
    path = tmp_path / "index.jsonl"
    _write(path, _rows(0, 120))
    indexes = oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json)
    key = ("root", str(path))
    _ready(indexes, key, path, "call-3")
    info = path.stat()
    path.write_bytes(path.read_bytes().replace(b'"call-90"', b'"call-Z9"', 1))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert _lookup(indexes, key, path, "absent-ref") is None
    rows, _ = _ready(indexes, key, path, "call-Z9")
    assert [row["scoped_call_id"] for row in rows] == ["t:call-90"]


def test_legacy_mixed_newlines_keep_exact_offsets(tmp_path, monkeypatch):
    monkeypatch.setattr(oi, "ARTIFACT_OFFSET_SCAN_CHUNK_BYTES", 17)
    path = tmp_path / "index.jsonl"
    # CRLF intentionally spans blocks; the final valid record has no separator.
    path.write_bytes(b'{"call_id": "a"}\r\n{"call_id": "b"}\r{"call_id": "c"}')
    indexes = oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json)
    key = ("root", str(path))
    for item in "abc":
        rows, _ = _ready(indexes, key, path, item)
        assert [row["call_id"] for row in rows] == [item]


def test_hash_collisions_are_filtered_by_exact_compare(tmp_path, monkeypatch):
    monkeypatch.setattr(oi, "_ref_hash", lambda value: 7)
    path = tmp_path / "index.jsonl"
    _write(path, _rows(0, 30))
    indexes = oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json)
    rows, _ = _ready(indexes, ("root", str(path)), path, "call-12")
    assert [row["call_id"] for row in rows] == ["call-12"]


def test_reader_fast_path_matches_legacy_for_oversized_index(tmp_path, monkeypatch):
    path = tmp_path / "index.jsonl"
    _write(path, _rows(0, 400) + [{"call_id": "call-9", "path": "/blobs/dup.json"}])
    monkeypatch.setattr(reader._ARTIFACT_INDEX_CACHE, "max_bytes", 1024)
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 1024)
    monkeypatch.setattr(reader, "_ARTIFACT_OFFSETS", oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json))
    legacy = reader._parsed_artifact_index(path, literal_ref="call-9")  # 首次：后台构建中，走原路径
    deadline = time.monotonic() + 10
    while not reader._ARTIFACT_OFFSETS.ready(("", str(path))) and time.monotonic() < deadline:
        time.sleep(0.02)
    fast = reader._parsed_artifact_index(path, literal_ref="call-9")
    assert [row.get("path") for row in fast[1]["call-9"]] == [row.get("path") for row in legacy[1]["call-9"]]
    assert reader._parsed_artifact_index(path, literal_ref="nope")[1] == {}


def test_repeated_scope_spans_bounded_reference_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(oi, "_REFERENCE_CHUNK_ITEMS", 4)
    path = tmp_path / "index.jsonl"
    rows = [{"call_id": f"call-{i}", "request_id": "held-scope"} for i in range(40)]
    _write(path, rows)
    indexes = oi.ArtifactOffsetIndexes(("call_id",), oi.tolerant_json, scope_fields=("request_id",))
    key = ("root", str(path))
    matches, _ = _ready(indexes, key, path, "held-scope")
    assert [row["call_id"] for row in matches] == [row["call_id"] for row in rows]
    with path.open("rb") as handle:
        for _ in range(36):
            handle.readline()
        matches, _ = indexes.lookup(key, handle, "held-scope", partial(open, path, "rb"), offset=handle.tell())
    assert [row["call_id"] for row in matches] == [row["call_id"] for row in rows[-4:]]


def test_stale_admission_does_not_rebuild_already_published_generation(tmp_path, monkeypatch):
    path = tmp_path / "index.jsonl"
    _write(path, _rows(0, 4))
    indexes = oi.ArtifactOffsetIndexes(FIELDS, oi.tolerant_json)
    key = ("root", str(path))
    _ready(indexes, key, path, "call-2")

    def forbidden(*_args, **_kwargs):
        pytest.fail("a late lookup re-enqueued the already published generation")

    monkeypatch.setattr(indexes._pool, "submit", forbidden)
    indexes._schedule(key, oi.index_generation(path.stat()), partial(open, path, "rb"), None)
