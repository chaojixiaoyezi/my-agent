"""旧账本在进程内只建一次地址窗口，查询不再探测旁库。"""
import json
import os
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import compact_checkpoint_scan as scan


@pytest.mark.parametrize("rows", [1024, 10240])
def test_legacy_log_scanned_once_without_db_probes(tmp_path, rows):
    path = tmp_path / "history.jsonl"
    with path.open("wb") as out:
        for i in range(rows):
            raw = json.dumps({"checkpoint_id": str(i), "generation": i + 1}).encode()
            out.write(raw.ljust(2047) + b"\n")
    probes, stat = [], os.lstat

    def counted(name, *args, **kwargs):
        if str(name).endswith(".offsets.sqlite3"):
            probes.append(name)
        return stat(name, *args, **kwargs)

    starts, read_rows = [], scan._checkpoint_byte_rows

    def observe(handle, through):
        starts.append(handle.tell())
        return read_rows(handle, through)

    with patch.object(os, "lstat", counted), patch.object(scan, "_checkpoint_byte_rows", observe):
        for i in range(10):
            with scan.checkpoint_row_lookup(path) as lookup:
                assert lookup(str(i))["generation"] == i + 1
        assert starts == [0]
        previous_eof = path.stat().st_size
        with path.open("ab") as out:
            out.write(b'{"checkpoint_id":"tail"}\n')
        with scan.checkpoint_row_lookup(path) as lookup:
            assert lookup("tail") == {"checkpoint_id": "tail"}
        assert starts == [0, previous_eof]
    assert len(probes) == 0
