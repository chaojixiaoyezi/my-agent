"""终态流只接管确实读到的那份单链接原件。"""
import os

import pytest

from agent_py_agent.agent.gateway_parts import recovery, stream_writer
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def stream(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    source = gateway_chunk_path(paths, "stream")
    stream_writer.write_chunk_event(source, {"kind": "progress", "text": "正在处理"})
    stream_writer.close_chunk_stream(source)
    yield paths, source, {"id": "stream", "status": "failed", "ok": False}
    stream_writer.close_chunk_stream(source)


def test_late_abort_survives_delayed_cleanup(stream):
    paths, source, response = stream
    before = source.read_bytes()
    with kept_files.one_commit(paths.root):
        target = recovery.repair_gateway_chunk_projection(paths, "stream", response)
        stream_writer.write_chunk_event(source, {"kind": "request_aborted"})
        stream_writer.close_chunk_stream(source)
    assert kept_files.read(target) == before
    assert source.read_bytes().count(b"request_aborted") == 1


def test_unmodified_chunk_is_retired_only_after_commit(stream):
    paths, source, response = stream
    with pytest.raises(InterruptedError), kept_files.one_commit(paths.root):
        target = recovery.repair_gateway_chunk_projection(paths, "stream", response)
        raise InterruptedError
    assert source.exists() and not kept_files.exists(target)
    assert recovery.repair_gateway_chunk_projection(paths, "stream", response) == target
    assert kept_files.exists(target) and not source.exists()


def test_shared_leaf_cannot_be_published(stream):
    paths, source, response = stream
    os.link(source, source.with_suffix(".other"))
    with pytest.raises(DataCorruptionError):
        recovery.repair_gateway_chunk_projection(paths, "stream", response)
    assert source.exists() and not kept_files.exists(paths.failed / source.name)
