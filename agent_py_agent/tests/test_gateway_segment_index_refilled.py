"""归档定位表是所有用户共用的一份：空了、没了、坏了都照归档文件重建，答复照常；归档过的请求不会变成“没有这回事”。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_r5_terminal_projection_recovery import _archive, _sweep


def _finish(paths, key):
    """一个请求照常结束：结果落账、答复发出、随即归档。"""
    _archive(paths, key)
    recovery._project_recovered_terminal_response(paths, key, True)


@pytest.fixture
def paths(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    return paths


def _boot(paths):
    """换一个进程：进程内的队列没有了，启动片重新登记策略。"""
    segments._terminal_loose_roots.clear()
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)


def _rows(paths):
    with closing(sqlite3.connect(paths.receipt_archive / segments._INDEX)) as db:
        return sorted(db.execute("SELECT * FROM files"))


def _damage(index, how):
    raw = index.read_bytes()
    if how == "gone":
        index.unlink()
    else:
        index.write_bytes({"empty": b"", "half": raw[:len(raw) // 2], "random": bytes((i * 37 + 11) % 256 for i in range(len(raw)))}[how])


@pytest.mark.parametrize("how", ["empty", "gone", "half", "random"])
def test_a_lost_or_damaged_index_is_refilled_from_the_archive_files(paths, how):
    _boot(paths)
    for number in range(40):
        _finish(paths, f"old-{number}")
    _sweep(paths)
    before, index = _rows(paths), paths.receipt_archive / segments._INDEX
    assert len([row for row in before if row[0] == "requests/terminal"]) == 40
    segment = next((paths.receipt_archive / "segments").glob("*.jsonl"))
    frame = segment.read_bytes().splitlines(keepends=True)[0]
    with segment.open("ab") as tail:  # 没发表成功的整帧，和断电留下的半截帧
        tail.write(frame.replace(b'"published":1', b'"published":0').replace(b"old-", b"cut-"))
        tail.write(frame[: len(frame) // 2])
    _damage(index, how)
    if how in ("half", "random"):  # 碰上坏文件的这一次报错并把它另存，下一次就好了
        with pytest.raises((DataCorruptionError, sqlite3.DatabaseError)):
            _boot(paths)
        assert list(index.parent.glob("terminal-segments.sqlite3.damaged-*"))
    _boot(paths)
    assert _rows(paths) == before
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old-7.json")
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "never.json") is None
    _finish(paths, "new")
    for _ in range(3):  # 重新登记的终态分几片排回保留期清理
        report = segments.compact_legacy_gateway_terminal_slice(paths, max_ms=5000, unlink_grace_seconds=0)
        assert not report["errors"], report
    assert report["complete"]
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "new.json")


def test_a_damaged_record_in_the_archive_costs_only_itself(paths, caplog):
    _boot(paths)
    for number in range(5):
        _finish(paths, f"old-{number}")
    segment = next((paths.receipt_archive / "segments").glob("*.jsonl"))
    raw = segment.read_bytes()
    at = raw.index(b"requests/terminal/old-2.json")
    segment.write_bytes(raw[: at - 30] + b"\x00" * 40 + raw[at + 10:])
    _damage(paths.receipt_archive / segments._INDEX, "empty")
    _boot(paths)
    names = {row[1] for row in _rows(paths) if row[0] == "requests/terminal"}
    assert names == {f"old-{number}.json" for number in (0, 1, 3, 4)}
    assert "GATEWAY_SEGMENT_FRAMES_DAMAGED count=1" in caplog.text


def test_a_reader_refills_an_empty_index_by_itself(paths):
    _boot(paths)
    _finish(paths, "old")
    _damage(paths.receipt_archive / segments._INDEX, "empty")
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old.json")
