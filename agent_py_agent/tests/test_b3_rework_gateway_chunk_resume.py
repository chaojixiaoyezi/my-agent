"""终态流投影按文件版本跨片比对，原件删除须核实完整双副本。"""

import os
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def duplicate_stream(tmp_path):
    # recovery.repair_gateway_chunk_projection 仅在目标不属于已启用 kept 家族（旧磁盘文件）时
    # 走 25ms 分片比对路径（_same_gateway_chunk_file / _open_chunk_for_compare），此处按旧文件摆场景。
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(paths)
        request_id, queued, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="原任务", save=False))
        claim = claim_request(paths, queued)
        assert claim is not None
        response = {"id": request_id, "status": "done", "ok": True}
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, request_id, terminal_response=response,
        )
        source = gateway_chunk_path(paths, request_id)
        target = paths.done / source.name
        event = b'{"kind":"progress","message":"same historical stream"}\n'
        content = event * (10 * 1024 * 1024 // len(event))
        source.write_bytes(content)
        target.write_bytes(content)
        yield paths, canonical, response, source, target


def _limit_compare_reads(monkeypatch, source):
    clock = [time.monotonic()]
    offsets = []
    original_open = recovery._open_chunk_for_compare

    class TimedRead:
        def __init__(self, handle):
            self.handle = handle

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size):
            offsets.append(self.tell())
            contents = self.handle.read(size)
            clock[0] += 0.001
            return contents

    @contextmanager
    def open_timed(path):
        with original_open(path) as handle:
            yield TimedRead(handle) if path == source else handle

    monkeypatch.setattr(recovery.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(recovery, "_open_chunk_for_compare", open_timed)
    return offsets, clock


@pytest.mark.parametrize("different_last_chunk", (False, True))
def test_terminal_projector_resumes_ten_mib_comparison_in_25ms_pages(
    duplicate_stream, monkeypatch, different_last_chunk,
):
    paths, canonical, _, source, target = duplicate_stream
    original_canonical = canonical.read_bytes()
    if different_last_chunk:
        with target.open("r+b") as handle:
            handle.seek(-2, 2)
            handle.write(b"!")
    original_target = target.read_bytes()
    offsets, clock = _limit_compare_reads(monkeypatch, source)
    index = RecoveryPendingIndex(paths.root)

    assert recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=25) == (0, [])
    assert source.exists() and index.page("terminal")
    for _ in range(15):
        clock[0] += 5
        projected, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=25)
        if projected or errors:
            break
    assert offsets.count(0) == 1
    assert offsets[-1] >= len(original_target) - 64 * 1024
    assert canonical.read_bytes() == original_canonical and target.read_bytes() == original_target
    if different_last_chunk:
        assert projected == 0
        assert [error["error_type"] for error in errors] == ["DataCorruptionError"]
        assert source.exists() and index.page("terminal")
        assert source.read_bytes()[-2:] != original_target[-2:]
    else:
        assert projected == 1 and not errors
        assert not source.exists() and not index.page("terminal")


@pytest.mark.parametrize("changed_side", ("source", "target"))
def test_compare_restarts_after_same_size_prefix_edit_with_restored_mtime(duplicate_stream, monkeypatch, changed_side):
    paths, canonical, _, source, target = duplicate_stream
    original_canonical = canonical.read_bytes()
    offsets, clock = _limit_compare_reads(monkeypatch, source)
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=25) == (0, [])
    assert offsets[-1] > 0
    changed = source if changed_side == "source" else target
    original = changed.stat()
    with changed.open("r+b") as handle:
        handle.write(b"!")
    os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert changed.stat().st_size == original.st_size
    assert changed.stat().st_mtime_ns == original.st_mtime_ns
    offsets.clear()
    clock[0] += 1
    projected, errors = recovery.repair_gateway_terminal_projections(paths, agent=None, slice_ms=25)
    assert projected == 0 and [error["error_type"] for error in errors] == ["DataCorruptionError"]
    assert offsets == [0]
    assert source.exists() and target.exists() and canonical.read_bytes() == original_canonical


@pytest.mark.parametrize("change", ("target_replaced", "source_hardlinked"))
def test_completed_comparison_requires_fresh_file_identity_under_the_commit_guard(
    duplicate_stream, monkeypatch, change,
):
    paths, canonical, response, source, target = duplicate_stream
    original_canonical = canonical.read_bytes()
    real_compare = recovery._same_gateway_chunk_file

    def compare_then_change(*args, **kwargs):
        assert real_compare(*args, **kwargs)
        if change == "target_replaced":
            replacement = target.with_suffix(".replacement")
            replacement.write_bytes(target.read_bytes())
            replacement.replace(target)
        else:
            os.link(source, source.with_suffix(".other"))
        return True

    monkeypatch.setattr(recovery, "_same_gateway_chunk_file", compare_then_change)
    error = BlockingIOError if change == "target_replaced" else DataCorruptionError
    with pytest.raises(error):
        recovery.repair_gateway_chunk_projection(paths, canonical.stem, response)
    assert source.exists() and target.exists() and canonical.read_bytes() == original_canonical
