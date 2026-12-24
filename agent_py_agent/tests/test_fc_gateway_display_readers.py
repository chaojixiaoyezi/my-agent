"""普通只读显示：同一批合成记录迁库前后的数量、年龄与覆盖状态相同。"""
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts.io import gateway_queue_stats
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir(mode=0o700)
    try:
        yield gateway_paths_from_root(root)
    finally:
        kept_files.close_connections(root, scope="gateway")


def _loose(folder: Path, name: str):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / name
    path.write_bytes(b"{}")
    return path


def _switch(paths, *names):
    for name in names:
        kept_files.switch_family(paths.root, kept_files.FAMILIES[name])


def test_gateway_stats_keep_loose_processing_after_only_pending_switches(paths):
    pending = _loose(paths.inbox, "one.json")
    processing = _loose(paths.processing, "two.json")
    with kept_files.writable_process_scope(False):
        before = gateway_queue_stats(paths)
        assert before.counts() == {"pending": 1, "processing": 1}
        _switch(paths, "gateway_request_pending")
        assert not pending.exists() and processing.is_file()
        after = gateway_queue_stats(paths)
        assert after.counts() == before.counts()
        assert after.oldest_pending_mtime == before.oldest_pending_mtime
        assert after.oldest_processing_mtime == before.oldest_processing_mtime
        assert processing.is_file()
