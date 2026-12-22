"""归档偏移页并发与前台索引查询边界的定向回归。"""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import tool_output_paths
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.memory_archive import tool_output_externalizer
from agent_py_agent.agent.memory_archive.artifact import offset_pages, reader
from agent_py_agent.agent.tooling.result_display import artifact_read_display
from agent_py_agent.agent.user_space import storage_lanes


def test_display_keeps_index_retry_metadata():
    payload = {"ok": False, "error_code": "artifact_unreadable",
               "index_state": "initializing", "retry_after_ms": 250}

    display = artifact_read_display(payload)

    assert display["index_state"] == "initializing"
    assert display["retry_after_ms"] == 250


def test_scoped_history_scan_stops_at_request_deadline(tmp_path, monkeypatch):
    historical = tmp_path / "runs"
    historical.mkdir()
    for number in range(40):
        (historical / f"run-{number}").mkdir()

    original = tool_output_paths.os.scandir
    probes, now = [], [0.0]

    # 每个历史目录在预算时钟上花 4 毫秒；机器自己的快慢不算进这 20 毫秒。
    def slow_scandir(path):
        if str(path).startswith(str(historical)):
            probes.append(path)
            now[0] += 0.004
        return original(path)

    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(reader, "time", clock)
    monkeypatch.setattr(tool_output_paths, "time", clock)
    monkeypatch.setattr(tool_output_paths.os, "scandir", slow_scandir)
    response = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
        root=tmp_path, artifact_ref="historical:missing", index_lookup_timeout_ms=20,
    ))

    assert response["index_state"] == "lookup_incomplete"
    assert response["reads_artifact_body"] is False
    assert 0 < len(probes) < 40


def test_short_reference_does_not_walk_history_or_resolve_unscoped_duplicate(tmp_path, monkeypatch):
    historical = tool_output_paths.tool_output_root(tmp_path / "runs" / "old-date" / "old-run" / "work")
    historical.mkdir(parents=True)
    (historical / "index.jsonl").write_text(
        '{"run_id":"old","call_id":"target","scoped_call_id":"old:target","output_externalized":false}\n'
    )
    index_dir = tool_output_paths.tool_output_root(tmp_path)
    index_dir.mkdir(parents=True)
    (index_dir / "index.jsonl").write_text(
        '{"run_id":"current","call_id":"target","scoped_call_id":"current:target","output_externalized":false}\n'
    )

    def unexpected_scan(_path):
        raise AssertionError("short references must not enumerate history")

    monkeypatch.setattr(tool_output_paths.os, "scandir", unexpected_scan)
    unknown = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(tmp_path, "target"))
    scoped = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
        tmp_path, "target", run_id="current", scope_mode="current_run",
    ))

    assert unknown["index_state"] == "lookup_incomplete"
    assert unknown["reads_artifact_body"] is False
    assert scoped["error_code"] == "artifact_not_externalized"


def test_first_waiters_join_same_build_and_wake_when_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 1024)
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 1024)
    index_dir = tool_output_paths.tool_output_root(tmp_path)
    index_dir.mkdir(parents=True)
    index = index_dir / "index.jsonl"
    row = {"run_id": "run", "call_id": "target", "scoped_call_id": "run:target",
           "output_externalized": False, "source_input": "x" * 1024}
    index.write_text(json.dumps(row) + "\n" + "{}\n" * 3000)
    pages = reader._ARTIFACT_PAGES
    original, join = pages._build_unit, pages.wait_for_build
    joined, proceed = threading.Semaphore(0), threading.Event()
    builds = []

    def synchronized(*args):
        builds.append(args)
        proceed.wait()
        return original(*args)

    def counted_join(*args):
        joined.release()
        return join(*args)

    monkeypatch.setattr(pages, "_build_unit", synchronized)
    monkeypatch.setattr(pages, "wait_for_build", counted_join)
    # 查找额度给足：这里看的是两个读者被同一次构建叫醒，漏叫就等到用例超时；额度用完的回答另有用例。
    request = reader.ReadToolOutputArtifactRequest(root=tmp_path, artifact_ref="run:target", run_id="run",
                                                   index_lookup_timeout_ms=600_000)
    with ThreadPoolExecutor(max_workers=2) as pool:
        readers = [pool.submit(reader.read_tool_output_artifact, request) for _ in range(2)]
        try:
            for _ in readers:
                joined.acquire()  # 两个读者都等在构建上，才放行构建
        finally:
            proceed.set()
        results = [item.result() for item in readers]
    pages.drain()

    assert [result["error_code"] for result in results] == ["artifact_not_externalized"] * 2
    assert len(builds) == 1


def test_transient_unwitnessed_generation_does_not_stop_background_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_output_externalizer, "ARTIFACT_OFFSET_MIN_BYTES", 1024)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 4096)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 1)
    index_dir = tool_output_paths.tool_output_root(tmp_path)
    index_dir.mkdir(parents=True)
    index = index_dir / "index.jsonl"
    index.write_text("{}\n" * 8000)
    source = reader._ArtifactIndexSource(tmp_path, index, index.relative_to(tmp_path).parts)
    original = offset_pages._scan_run
    appended = False

    def interrupted(descriptor, start, *args):
        nonlocal appended
        if start and not appended:
            appended = True
            tool_output_externalizer._append_index_with_witness(index, {"call_id": "later"})
            # 模拟读取 FD 时观察到尚未对应任何已发表见证的中间代次。
            args[-1].broken = True
        return original(descriptor, start, *args)

    monkeypatch.setattr(offset_pages, "_scan_run", interrupted)
    pages = offset_pages.ArtifactOffsetPages(("call_id",), json.loads)
    pages.schedule(source, index.stat())
    pages.drain()

    assert appended
    doc = json.loads((index_dir / offset_pages.pages_doc_name(index.name)).read_text())
    assert doc["covered"] == os.stat(index).st_size


def test_append_pending_witness_keeps_published_watermark(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_output_externalizer, "ARTIFACT_OFFSET_MIN_BYTES", 1024)
    index_dir = tool_output_paths.tool_output_root(tmp_path)
    index_dir.mkdir(parents=True)
    index = index_dir / "index.jsonl"
    index.write_text('{"call_id":"seed"}\n' * 5000)
    manifest = index_dir / offset_pages.pages_doc_name(index.name)

    def build_slice():
        directory = os.open(index_dir, os.O_RDONLY)
        try:
            with index.open("rb") as handle, locked_json_path(manifest, blocking=False):
                return offset_pages._extend_locked(
                    directory, index.name, handle.fileno(), "", json.loads,
                    lambda row: {row["call_id"]}, 32 * 1024, 32 * 1024, time.monotonic() + 1, index,
                )
        finally:
            os.close(directory)

    assert build_slice()[0] > 0
    watermark = manifest.read_bytes()
    published = json.loads(watermark)["covered"]
    entered, release = threading.Event(), threading.Event()
    original = tool_output_externalizer._publish_append_witness

    def paused_witness(*args):
        entered.set()
        release.wait()
        original(*args)

    monkeypatch.setattr(tool_output_externalizer, "_publish_append_witness", paused_witness)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(tool_output_externalizer._append_index_with_witness, index, {"call_id": "later"})
        try:
            entered.wait()
            with pytest.raises(BlockingIOError):
                build_slice()
            assert manifest.read_bytes() == watermark
        finally:
            release.set()
        writer.result()

    assert build_slice()[0] > 0
    assert json.loads(manifest.read_bytes())["covered"] > published
