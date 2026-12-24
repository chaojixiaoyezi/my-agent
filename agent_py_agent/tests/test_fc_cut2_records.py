"""普通合成记录：结构调用预算和独立写者的可见性，不按耗时判定。"""

import json
import os
from unittest.mock import patch

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked


@pytest.mark.skipif(os.name == "nt", reason="POSIX JSONL append uses a native positional read")
def test_clean_jsonl_append_checks_tail_in_one_file_call(tmp_path):
    path = tmp_path / "records.jsonl"
    seed = b'{"id": 0}\n'
    path.write_bytes(seed)
    path.chmod(0o600)
    with (
        patch.object(os, "lseek", wraps=os.lseek) as seek,
        patch.object(os, "read", wraps=os.read) as read,
        patch.object(os, "pread", wraps=os.pread) as pread,
    ):
        append_private_jsonl_records_unlocked(path, [{"id": 1}, {"id": 2}])
    assert seek.call_count + read.call_count + pread.call_count == 1
    assert pread.call_args.args[1:] == (1, len(seed) - 1)
    assert path.read_bytes() == seed + b'{"id": 1}\n{"id": 2}\n'


def test_jsonl_next_append_sees_external_complete_json_without_final_lf(tmp_path):
    path = tmp_path / "records.jsonl"
    append_private_jsonl_records_unlocked(path, [{"id": 1}])
    with path.open("ab") as other:
        other.write('{"title":"另一个写者","id":2}'.encode())
    append_private_jsonl_records_unlocked(path, [{"id": 3}])
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == [
        {"id": 1}, {"id": 2, "title": "另一个写者"}, {"id": 3},
    ]
