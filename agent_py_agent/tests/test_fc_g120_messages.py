"""合成的同线程历史：记录实际清单调用和 JSONL 读取字节，保留原行、游标及错误。"""
from io import BytesIO
from unittest.mock import call, patch

import pytest

from agent_py_agent.agent.conversation import history_page, message_cursor, message_scan
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.support.curator_scan_cases import encode_row, observe_reads, settle_files


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "thread-120.jsonl"
    rows = [MessageLogEntry("m1", path.stem, "user", "问题"),
            MessageLogEntry("m2", path.stem, "assistant", "回答🙂")]
    raw = b"".join(encode_row(row.to_dict()) for row in rows)
    path.write_bytes(raw)
    return path, rows, raw


@pytest.mark.parametrize(("target", "start"), [("", 0), ("m1", 1)])
def test_cursor_without_tail_hint_only_reads_manifest_around_open(transcript, target, start):
    path, rows, _raw = transcript
    if target:
        settle_files([path])
        # m1 的已知位置不在 EOF；它可定位，却不能证明没有后续消息。
        assert message_cursor.read_after_rows(path, "", 8) == ([row.to_dict() for row in rows], [])
    with patch.object(message_scan, "transcript_manifest", wraps=message_scan.transcript_manifest) as reads:
        found, errors = message_cursor.read_after_rows(path, target, 8)
    assert (found, errors) == ([row.to_dict() for row in rows[start:]], [])
    assert reads.call_args_list == [call(path), call(path)]


@pytest.mark.parametrize("prime_tail_hint", [False, True])
def test_invalid_manifest_never_becomes_an_empty_tail(tmp_path, prime_tail_hint):
    path = tmp_path / "thread-120.jsonl"
    path.touch()
    if prime_tail_hint:
        settle_files([path])
        assert message_cursor.read_after_rows(path, "", 8) == ([], [])
        with patch.object(message_scan, "transcript_manifest", wraps=message_scan.transcript_manifest) as reads:
            assert message_cursor.read_after_rows(path, "", 8) == ([], [])
        reads.assert_called_once_with(path)
    path.with_suffix(".manifest.json").write_bytes(b"{broken")
    with pytest.raises(DataCorruptionError, match="canonical transcript segment manifest is invalid"):
        message_cursor.read_after_rows(path, "", 8)


def test_latest_page_reads_the_block_once(transcript, monkeypatch):
    path, rows, raw = transcript
    counts = observe_reads(monkeypatch, [path])
    page = history_page.read_conversation_history_page(path, path.stem, limit=2)
    assert (page.rows, page.before, page.after, page.errors) == (tuple(rows), 0, len(raw), ())
    # 单块样本：实际正文，加打开时和使用游标时各一次末字节核对。
    assert counts.bytes <= len(raw) + 2


def test_unterminated_tail_and_midrow_cursor(transcript):
    path, rows, raw = transcript
    with path.open("ab") as out:
        out.write(b'{"unfinished":')
    page = history_page.read_conversation_history_page(path, path.stem)
    assert (page.rows, page.before, page.after, page.errors) == (tuple(rows), 0, len(raw), ())
    bad = history_page.read_conversation_history_page(path, path.stem, before=len(raw) - 1)
    assert not bad.rows
    assert bad.errors == ({"error_code": "CLIENT_HISTORY_LOAD_FAILED", "error_type": "ValueError"},)


def test_default_page_keeps_last_complete_line_if_frozen_lf_changed(transcript):
    path, rows, raw = transcript
    # 固定“打开时完整、分页时末 LF 不在”的次序，不依赖线程时序。
    snapshot = BytesIO(raw[:-1] + b" ")
    snapshot.complete_end = snapshot.end = len(raw)
    with patch.object(history_page, "TranscriptReader", return_value=snapshot):
        page = history_page.read_conversation_history_page(path, path.stem)
    boundary = len(encode_row(rows[0].to_dict()))
    assert (page.rows, page.before, page.after, page.errors) == ((rows[0],), 0, boundary, ())
