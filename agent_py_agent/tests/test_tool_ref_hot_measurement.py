"""07 steer2：同1000根字节语料计量高频真实调用入口。"""
from __future__ import annotations

import gc
import hashlib
import json
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import display_archive
from agent_py_agent.agent.common.tool_output_paths import tool_output_index_paths_for_lookup
from agent_py_agent.agent.memory_archive import compact_tool_output_refs as refs
from agent_py_agent.agent.memory_archive import control_plane
from agent_py_agent.agent.memory_archive.artifact import reader
from agent_py_agent.agent.memory_store.promotion import LocalStoreToolEvidenceVerifier
from agent_py_agent.agent.tooling.artifact import ReadArtifactTool
from agent_py_agent.tests.helper_tool_ref_isolation import run_measurement_isolated
from agent_py_agent.tests.test_tool_ref_scope_measurement import (
    _corpus,
    _install_meter,
    expected_index_paths,
)

ARTIFACT_CALL_ID = "hit-0-tool_output"
ARTIFACT_REF = f"request-hit:{ARTIFACT_CALL_ID}"
ARTIFACT_CONTENT = "synthetic display"
PRIMARY_ARTIFACT_MODES = frozenset({"artifact", "display", "estimate"})


@pytest.mark.parametrize("mode", ["artifact", "display", "estimate", "promotion", "control", "carry"])
def test_large_hot_entry_read_work(monkeypatch, mode: str, request) -> None:
    if run_measurement_isolated(request):
        return
    tmp_path: Path = request.getfixturevalue("tmp_path")
    index_bytes, corpus_sha256 = hot_corpus(tmp_path)
    primary_bytes = (tmp_path / "blobs/tool_outputs/index.jsonl").stat().st_size
    stats = {"json_loads": 0, "lookups": 0, "index_opens": 0, "read_bytes": 0}
    opened_indexes = []
    with monkeypatch.context() as context:
        _install_meter(context, stats, opened_indexes)
        gc.collect()
        tracemalloc.start()
        start = time.perf_counter()
        try:
            result = invoke_hot(mode, tmp_path)
            stats["seconds"] = round(time.perf_counter() - start, 6)
            stats["peak_bytes"] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    stats.update(mode=mode, index_bytes=index_bytes, corpus_sha256=corpus_sha256)
    print("\nE11E_HOT_MEASURE=" + json.dumps(stats, sort_keys=True))
    assert_hot_result(mode, result)
    expected_paths = expected_index_paths(tmp_path)
    if mode in PRIMARY_ARTIFACT_MODES:
        # 完整引用先查主索引，随后核验同一索引的缓存摘要。历史目录没有参与此次查找。
        assert stats["lookups"] == 0
        assert stats["index_opens"] == 2
        assert opened_indexes == expected_paths[:1] * 2
        assert stats["read_bytes"] == primary_bytes * 2
        assert stats["json_loads"] == (18 if mode == "estimate" else 19)
    else:
        assert stats["lookups"] == 1
        assert stats["index_opens"] == 1000
        assert opened_indexes == expected_paths
        assert stats["read_bytes"] == index_bytes
        assert stats["json_loads"] == (16006 if mode == "promotion" else 16012)
    assert stats["peak_bytes"] < 3 * 1024 * 1024


def invoke_hot(mode: str, root: Path):
    if mode == "artifact":
        return ReadArtifactTool(root).execute({"artifact_ref": ARTIFACT_REF, "max_chars": 64})
    if mode == "display":
        event = SimpleNamespace(result=SimpleNamespace(metadata={"archive_output_record": {
            "output_externalized": True, "call_id": ARTIFACT_CALL_ID, "scoped_call_id": ARTIFACT_REF}}),
            request=SimpleNamespace(agent=SimpleNamespace(root=root, owner_home=root), params=SimpleNamespace(task_attributes={})),
            call=SimpleNamespace(run_id="request-hit"))
        return display_archive._original_output(event)
    if mode == "estimate":
        return reader.estimate_tool_output_artifact_size(reader.ReadToolOutputArtifactRequest(root, ARTIFACT_REF))
    if mode == "promotion":
        verifier = LocalStoreToolEvidenceVerifier(object(), owner_id="synthetic", owner_root=root)
        return verifier.verify({"owner_id": "synthetic", "run_id": "request-hit", "call_id": "hit-0-tool_output", "tool": "read_file"})
    if mode == "carry":
        return refs.carried_tool_call_records(root, {"request_id": "request-hit"})
    return control_plane.query_memory_control_plane(root, control_plane.MemoryControlPlaneQueryOptions(run_id="request-hit"))


def hot_corpus(root: Path) -> tuple[int, str]:
    _corpus(root)
    index = root / "blobs/tool_outputs/index.jsonl"
    artifact = index.parent / f"{ARTIFACT_CALL_ID}.txt"
    body = ARTIFACT_CONTENT.encode()
    digest = hashlib.sha256(body).hexdigest()
    artifact.write_text(json.dumps({"kind": "tool_output", "content": ARTIFACT_CONTENT}), encoding="utf-8")
    rows = [json.loads(line) for line in index.read_bytes().splitlines()]
    for row in rows:
        if row["call_id"] == ARTIFACT_CALL_ID:
            row.update(path=str(artifact), scoped_call_id=ARTIFACT_REF, sha256=digest, size_bytes=len(body))
    index.write_bytes(b"\n".join(json.dumps(row).encode() for row in rows) + b"\n")
    total, digest = 0, hashlib.sha256()
    for path in tool_output_index_paths_for_lookup(root):
        content = path.read_bytes()
        total += len(content)
        digest.update(content)
    return total, digest.hexdigest()


def assert_hot_result(mode: str, result) -> None:
    if mode == "artifact":
        assert result.ok is True, result.output
        payload = json.loads(result.output)
        assert payload["content"] == ARTIFACT_CONTENT
        assert payload["artifact_ref"] == ARTIFACT_REF
        assert payload["content_hash_verified"] is True
        return
    if mode == "display":
        assert result == ARTIFACT_CONTENT
        return
    if mode == "estimate":
        assert result == len(ARTIFACT_CONTENT.encode())
        return
    if mode == "promotion":
        assert result is None  # 原语料没有operation成功事实，不能因匹配身份而证明晋升成功
        return
    if mode == "carry":
        assert len(result) == 6
        return
    assert len(result["tool_outputs"]) == 6
