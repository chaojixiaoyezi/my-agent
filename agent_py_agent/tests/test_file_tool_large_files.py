"""文件工具不把很大的已有文件整份读进 Gateway，重复行很多的文件也能很快改完。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_py_agent.agent.tooling import _filesystem_display, _filesystem_helpers
from agent_py_agent.agent.tooling._filesystem_edit import EditFileTool
from agent_py_agent.agent.tooling._filesystem_patch import ApplyPatchTool
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool

_UPDATE = "*** Begin Patch\n*** Update File: big.log\n@@\n-needle\n+changed\n*** End Patch"
_DELETE = "*** Begin Patch\n*** Delete File: big.log\n*** End Patch"


@pytest.mark.parametrize(("tool", "arguments"), [
    (EditFileTool, {"path": "big.log", "old_string": "needle", "new_string": "changed"}),
    (ApplyPatchTool, {"patch": _UPDATE}),
    (WriteFileTool, {"path": "big.log", "content": "short"}),
])
def test_too_large_file_is_refused_unchanged_with_the_way_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: type, arguments: dict,
) -> None:
    monkeypatch.setattr(_filesystem_helpers, "_WHOLE_FILE_MAX_BYTES", 2 << 20)
    target = tmp_path / "big.log"
    target.write_bytes(b"line\n" * 600_000 + b"needle\n")
    before = target.stat()
    outcome = tool(tmp_path).execute(arguments)
    assert not outcome.ok and outcome.error_code == "ARTIFACT_TOO_LARGE" and outcome.effect_outcome == "not_started"
    assert "2.9 MB" in outcome.output and "2 MB" in outcome.output and "run_command" in outcome.output
    assert (target.stat().st_mtime_ns, target.stat().st_size) == (before.st_mtime_ns, before.st_size)


def test_too_large_file_can_still_be_deleted_and_appended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_filesystem_helpers, "_WHOLE_FILE_MAX_BYTES", 1000)
    target = tmp_path / "big.log"
    target.write_text("line\n" * 600)
    assert WriteFileTool(tmp_path).execute({"path": "big.log", "content": "last\n", "mode": "append"}).ok
    assert target.read_text().endswith("line\nlast\n")
    assert ApplyPatchTool(tmp_path).execute({"patch": _DELETE}).ok and not target.exists()


def test_one_edit_among_many_equal_lines_is_quick_and_exact(tmp_path: Path) -> None:
    lines = ["0,0,0"] * 65_000
    lines[40_000] = "needle"
    (tmp_path / "data.csv").write_text("\n".join(lines))
    started = time.thread_time()
    outcome = EditFileTool(tmp_path).execute({"path": "data.csv", "old_string": "needle", "new_string": "changed"})
    assert time.thread_time() - started < 5
    lines[40_000] = "changed"
    assert outcome.ok and (tmp_path / "data.csv").read_text() == "\n".join(lines)
    assert "changed" in outcome.output and "第 39993-40009 行" in outcome.output
    display = outcome.result_envelope["display"]
    assert (display["lines_added"], display["lines_removed"], display["hidden_lines"]) == (1, 1, 0)
    assert [(row["kind"], row.get("old_line"), row.get("new_line")) for row in display["lines"]] == [
        ("header", None, None), *(("context", n, n) for n in (39998, 39999, 40000)), ("remove", 40001, None),
        ("add", None, 40001), *(("context", n, n) for n in (40002, 40003, 40004)),
    ]


def test_word_replaced_in_every_second_line_is_shown_line_by_line(tmp_path: Path) -> None:
    text = "".join(f"0,0\nrow-{n}\n" for n in range(30_000))
    (tmp_path / "data.csv").write_text(text)
    started = time.thread_time()
    outcome = EditFileTool(tmp_path).execute(
        {"path": "data.csv", "old_string": "row-", "new_string": "ROW-", "replace_all": True})
    assert time.thread_time() - started < 5
    assert outcome.ok and (tmp_path / "data.csv").read_text() == text.replace("row-", "ROW-")
    display = outcome.result_envelope["display"]
    assert (display["lines_added"], display["lines_removed"]) == (30_000, 30_000)
    assert [row["text"] for row in display["lines"][1:4]] == ["0,0", "row-0", "ROW-0"]


def test_huge_diff_keeps_the_first_rows_and_counts_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_filesystem_display, "_DIFF_MAX_ROWS", 100)
    display = _filesystem_display.build_text_diff_display("a", "old\n" * 500, "")
    assert len(display["lines"]) == 100 and display["hidden_lines"] == 401 and display["lines_removed"] == 500
