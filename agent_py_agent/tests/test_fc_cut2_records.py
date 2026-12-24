"""普通合成记录：结构调用预算和独立写者的可见性，不按耗时判定。"""

import json
import os
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.memory_archive.storage import _read_tail_jsonl_text, _verify_record_exists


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


def test_small_archive_reads_identical_bytes_with_one_size_or_position_call(tmp_path):
    path = tmp_path / "archive.jsonl"
    text = '{"event_id":"a","text":"正常归档"}\n'
    path.write_text(text, encoding="utf-8")
    with path.open("rb") as file:
        observed = Mock(wraps=file)
        with (
            patch.object(Path, "open", return_value=nullcontext(observed)),
            patch.object(os, "fstat", wraps=os.fstat) as stat_file,
        ):
            actual = _read_tail_jsonl_text(path, min_bytes=256 * 1024)
    assert actual == text
    assert observed.seek.call_count + observed.tell.call_count + stat_file.call_count == 1
    assert observed.read.call_count == 1


def test_archive_verification_reads_next_writers_full_record(tmp_path):
    path = tmp_path / "archive.jsonl"
    first = {"event_id": "a", "text": "先写"}
    later = {"event_id": "b", "text": "后写", "part": [17, 23]}
    append_private_jsonl_records_unlocked(path, [first])
    _verify_record_exists(path, key="event_id", value="a", expected=first)
    append_private_jsonl_records_unlocked(path, [later])
    _verify_record_exists(path, key="event_id", value="b", expected=later)
    _verify_record_exists(path, key="event_id", value="a", expected=first)
