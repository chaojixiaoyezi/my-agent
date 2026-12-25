"""归档定位表在 gateway_state.sqlite3 的 gw_seg_* 表里：清空、删库或坏行重置后都照归档段重建，归档过的请求不会变成“没有这回事”。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import kept_archive, recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_r5_terminal_projection_recovery import _archive

_ARCHIVE_OFFSET_SECONDS = 8 * 86400


def _finish(paths, key):
    """一个请求照常结束：结果落账、答复发出，留待满期归档进段文件。"""
    _archive(paths, key)
    recovery._project_recovered_terminal_response(paths, key, True)


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "owners" / "local" / "segrefill" / "workspace/runtime/services/gateway"
    paths = gateway_paths_from_root(root)
    ensure_gateway_folders(paths)
    return paths


def _db_path(paths) -> Path:
    return kept_files.db_path_for_root(paths.root, "gateway")


def _boot(paths):
    """模拟换一个进程：清掉本进程内存缓存与空闲连接。"""
    segments._terminal_loose_roots.clear()
    kept_archive._ROUNDS.pop(str(paths.root), None)
    kept_files.close_connections(paths.root, scope="gateway")


def _sweep_archive(paths, *, now: float) -> None:
    for _ in range(10):
        report = segments.compact_legacy_gateway_terminal_slice(
            paths, max_ms=5000, unlink_grace_seconds=0, now=now,
        )
        assert not report["errors"], report
        if report["complete"]:
            return
    raise AssertionError("归档分片未在有界轮次内完成")


def _rows(paths):
    with closing(sqlite3.connect(_db_path(paths))) as db:
        return sorted(db.execute("SELECT * FROM gw_seg_files"))


def _clear_index_tables(paths) -> None:
    _boot(paths)
    with closing(sqlite3.connect(_db_path(paths))) as db:
        with db:
            db.execute("DELETE FROM gw_seg_files")
            db.execute("DELETE FROM gw_seg_scan")


def _damage(paths, how: str) -> None:
    db_path = _db_path(paths)
    if how == "empty_table":
        _clear_index_tables(paths)
    elif how == "corrupt_row":
        _boot(paths)
        with closing(sqlite3.connect(db_path)) as db:
            with db:
                db.execute(
                    "UPDATE gw_seg_files SET sha256='bad', offset=-1 "
                    "WHERE directory='requests/terminal' AND name='old-7.json'"
                )
    elif how == "delete_db":
        _boot(paths)
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    elif how == "empty_db_file":
        _boot(paths)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        db_path.write_bytes(b"")
    else:
        raise ValueError(f"unknown damage mode: {how}")


@pytest.mark.parametrize("how", ["empty_table", "corrupt_row", "delete_db", "empty_db_file"])
def test_a_lost_or_damaged_index_is_refilled_from_the_archive_files(paths, how):
    for number in range(40):
        _finish(paths, f"old-{number}")
    archive_now = time.time() + _ARCHIVE_OFFSET_SECONDS
    _sweep_archive(paths, now=archive_now)
    before = _rows(paths)
    assert len([row for row in before if row[0] == "requests/terminal"]) == 40
    segment = next((paths.receipt_archive / "segments").glob("*.jsonl"))
    frame = segment.read_bytes().splitlines(keepends=True)[0]
    with segment.open("ab") as tail:  # 没发表成功的整帧，和断电留下的半截帧
        tail.write(frame.replace(b'"published":1', b'"published":0').replace(b"old-", b"cut-"))
        tail.write(frame[: len(frame) // 2])
    _damage(paths, how)
    if how == "corrupt_row":
        with pytest.raises(DataCorruptionError):
            segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old-7.json")
        assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old-8.json")
        _clear_index_tables(paths)
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old-7.json")
    assert _rows(paths) == before
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "never.json") is None
    _finish(paths, "new")
    _sweep_archive(paths, now=archive_now + 4000)
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "new.json")


def test_a_damaged_record_in_the_archive_costs_only_itself(paths, caplog):
    for number in range(5):
        _finish(paths, f"old-{number}")
    _sweep_archive(paths, now=time.time() + _ARCHIVE_OFFSET_SECONDS)
    segment = next((paths.receipt_archive / "segments").glob("*.jsonl"))
    raw = segment.read_bytes()
    at = raw.index(b"requests/terminal/old-2.json")
    segment.write_bytes(raw[: at - 30] + b"\x00" * 40 + raw[at + 10:])
    _clear_index_tables(paths)
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old-0.json")
    names = {row[1] for row in _rows(paths) if row[0] == "requests/terminal"}
    assert names == {f"old-{number}.json" for number in (0, 1, 3, 4)}
    assert "GATEWAY_SEGMENT_FRAMES_DAMAGED count=1" in caplog.text


def test_a_reader_refills_an_empty_index_by_itself(paths):
    _finish(paths, "old")
    _sweep_archive(paths, now=time.time() + _ARCHIVE_OFFSET_SECONDS)
    _clear_index_tables(paths)
    assert segments.lookup_gateway_terminal_segment(paths, "requests/terminal", "old.json")
