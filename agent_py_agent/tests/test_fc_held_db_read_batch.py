"""同一投影的公开读入口：只数与真实合成数据直接相关的文件观测和 SQLite 打开。"""

import os
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.io import verified_read_cache


def test_no_queries_need_no_stamp(tmp_path, monkeypatch):
    stamp = Mock(wraps=verified_read_cache.projection_file_stamp)
    reader = Mock()
    monkeypatch.setattr(verified_read_cache, "projection_file_stamp", stamp)
    assert verified_read_cache.read_verified_projection_keys(tmp_path / "example.db", iter(()), reader) == {}
    assert stamp.call_count == reader.call_count == 0


@pytest.mark.skipif(os.name == "nt" or os.stat not in os.supports_dir_fd,
                    reason="此计数针对 POSIX 的目录相对 stat")
def test_missing_main_file_needs_only_its_own_stat(tmp_path, monkeypatch):
    name = "missing.db"
    real_stat = os.stat
    leaves = []

    def count_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            leaves.append(path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", count_stat)
    assert verified_read_cache.projection_file_stamp(tmp_path / name) is None
    assert leaves == [name]
