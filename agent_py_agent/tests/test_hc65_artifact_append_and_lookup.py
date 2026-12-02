"""大产物索引在真实追加和重建交错下仍可认证访问（锚定源走持久偏移页）。"""
from __future__ import annotations

import json
import threading

import pytest

from agent_py_agent.agent.memory_archive import tool_output_externalizer as writer
from agent_py_agent.agent.memory_archive.artifact import offset_index as oi
from agent_py_agent.agent.memory_archive.artifact import offset_pages, reader
from agent_py_agent.agent.tooling.artifact import ReadArtifactTool


@pytest.fixture
def running_index(tmp_path, monkeypatch):
    indexes = offset_pages.ArtifactOffsetPages(reader._INDEX_LITERAL_FIELDS, oi.tolerant_json, scope_fields=("run_id",))
    monkeypatch.setattr(reader, "_ARTIFACT_PAGES", indexes)
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 100)
    monkeypatch.setattr(writer, "ARTIFACT_OFFSET_MIN_BYTES", 100)
    # 缩小直扫上限，让小夹具也走持久页的后台首建与请求路径有界扩展。
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 100)
    try:
        yield indexes, tmp_path / "blobs/tool_outputs/index.jsonl"
    finally:
        indexes._pool.shutdown()


def _ready(path):
    doc = path.with_name(f".{path.name}.offsets-v1")
    return doc.exists() and json.loads(doc.read_bytes())["covered"] > 0


def _cold_scans(monkeypatch, after=None):
    """记录从 0 开始的整源扫描（首建）；尾部扩展从覆盖水位开始，不计入。"""
    scans = []
    original = offset_pages._scan_run

    def scan(descriptor, start, limit, size, decode, references, digest):
        build = original(descriptor, start, limit, size, decode, references, digest)
        if start == 0:
            scans.append(size)
            if after is not None:
                after()
        return build

    monkeypatch.setattr(offset_pages, "_scan_run", scan)
    return scans


def _externalize(root, call, run="current-run"):
    return writer.externalize_tool_output_record(writer.ExternalizeToolOutputRequest(
        root=root, tool="read_file", call_id=call, output=f"正文-{call}", ok=True,
        run_id=run, request_id="request", attempt_id="attempt", turn_id="turn", force_externalize=True,
    ))


def _execute(tool, ref, run="current-run"):
    return json.loads(tool.execute({
        "artifact_ref": ref, "run_id": run, "request_id": "request",
        "__artifact_read_scope_mode": "current_run",
    }).output)


def test_cold_projection_publishes_under_real_append_and_serves_public_tool(tmp_path, monkeypatch, running_index):
    indexes, path = running_index
    artifact = _externalize(tmp_path, "before")
    for index in range(16):
        writer._append_index_with_witness(path, {"call_id": f"padding-{index}", "extra": "z" * 2000})
    monkeypatch.setattr(oi, "ARTIFACT_OFFSET_SCAN_CHUNK_BYTES", 4096)
    scanned = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_read = offset_pages._PositionalReader.read
    original_build = indexes._build

    def read_and_append(source, size):
        for index in range(6):
            writer._append_index_with_witness(path, {"call_id": f"growth-{source.position}-{index}"})
        return original_read(source, size)

    def pause_after_scan():
        scanned.set()
        assert release.wait(10)

    def report_finish(*args):
        try:
            return original_build(*args)
        finally:
            finished.set()

    monkeypatch.setattr(offset_pages._PositionalReader, "read", read_and_append)
    scans = _cold_scans(monkeypatch, pause_after_scan)
    monkeypatch.setattr(indexes, "_build", report_finish)
    tool = ReadArtifactTool(tmp_path)
    try:
        pending = _execute(tool, artifact["scoped_call_id"])
        assert pending["index_state"] == "initializing"
        assert scanned.wait(10)
        later = _externalize(tmp_path, "during-scan")
    finally:
        release.set()
    assert finished.wait(10)
    assert _ready(path)
    assert len(scans) == 1
    monkeypatch.setattr(offset_pages._PositionalReader, "read", original_read)
    # 后台按通道单元续建到覆盖当前长度（续建单元从覆盖水位开始，不是冷扫）；等这条单元链结束再验证读取。
    indexes.drain()
    _cold_scans(monkeypatch, lambda: pytest.fail("appended tail caused a repeat cold scan"))
    for n in range(4):
        _externalize(tmp_path, f"live-{n}")
        assert _execute(tool, artifact["scoped_call_id"])["content"] == "正文-before"
        assert _execute(tool, later["scoped_call_id"])["content"] == "正文-during-scan"
        denied = _execute(tool, "current-run:never-registered")
        assert denied["error_code"] == "artifact_not_registered"
        assert denied["reads_artifact_body"] is False
    denied = _execute(tool, artifact["scoped_call_id"], run="different-run")
    assert not denied["ok"]
    assert denied["reads_artifact_body"] is False


def test_cold_read_completes_with_append_at_every_publication_attempt(tmp_path, monkeypatch, running_index):
    indexes, path = running_index
    artifact = _externalize(tmp_path, "first")
    # Move first out of the directly authenticated suffix; only a published
    # stable prefix can resolve this real artifact.
    for n in range(oi.ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT + 1):
        writer._append_index_with_witness(path, {"call_id": f"warmup-{n}"})
    finished = threading.Event()
    original_build = indexes._build

    def report_finish(*args):
        try:
            return original_build(*args)
        finally:
            finished.set()

    monkeypatch.setattr(indexes, "_build", report_finish)
    scans = _cold_scans(monkeypatch, lambda: _externalize(tmp_path, f"append-during-publication-{len(scans)}"))
    tool = ReadArtifactTool(tmp_path)
    assert _execute(tool, artifact["scoped_call_id"])["index_state"] == "initializing"
    assert finished.wait(10)
    # 发布期间的追加让首个单元之后仍有尾部，后台按单元续建；等这条单元链结束再读。
    indexes.drain()
    result = _execute(tool, artifact["scoped_call_id"])
    assert result.get("content") == "正文-first", result
    assert len(scans) == 1
    assert _ready(path)


def test_public_lookup_waits_for_inflight_append_witness(tmp_path, monkeypatch, running_index):
    indexes, path = running_index
    artifact = _externalize(tmp_path, "registered")
    done = threading.Event()
    original_build = indexes._build

    def tracked(*args):
        try:
            return original_build(*args)
        finally:
            done.set()

    monkeypatch.setattr(indexes, "_build", tracked)
    tool = ReadArtifactTool(tmp_path)
    _execute(tool, artifact["scoped_call_id"])
    assert done.wait(10)
    assert _ready(path)

    bytes_written, release, published = (threading.Event() for _ in range(3))
    original_publish = writer._publish_append_witness
    original_open = reader._ArtifactIndexSource.open_append_witness

    def hold_witness(*args):
        bytes_written.set()
        assert release.wait(10)
        original_publish(*args)
        published.set()

    def observe_witness(source):
        try:
            return original_open(source)
        finally:
            release.set()
            assert published.wait(10)

    monkeypatch.setattr(writer, "_publish_append_witness", hold_witness)
    monkeypatch.setattr(reader._ArtifactIndexSource, "open_append_witness", observe_witness)
    worker = threading.Thread(target=_externalize, args=(tmp_path, "inflight"))
    worker.start()
    try:
        assert bytes_written.wait(10)
        outcome = _execute(tool, artifact["scoped_call_id"])
        assert outcome.get("content") == "正文-registered", outcome
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
