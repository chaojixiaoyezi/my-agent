"""读取、修改和命令工具的拒绝只建议只读核对，不执行替代操作。"""
import json

import pytest

from agent_py_agent.agent.tooling._filesystem_edit import EditFileTool
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.tooling._filesystem_patch import ApplyPatchTool
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.agent.tooling.shell import ShellTool


def _check_read_call(result, tool, arguments):
    call = tool.model_spec.name + "("
    assert call in result.next_action
    params, _ = json.JSONDecoder().raw_decode(result.next_action.split(call, 1)[1])
    assert params == arguments and validate_tool_input(params, tool.model_spec.input_schema).ok
    followup = tool.execute(params)
    assert followup.ok, followup.output
    return followup


@pytest.mark.parametrize("method", ["edit", "write", "patch"])
def test_stale_precondition_points_to_exact_file(tmp_path, method):
    name = '旧"版本.txt'
    path = tmp_path / name
    path.write_text("当前正文\n")
    if method == "patch":
        patch = f"*** Begin Patch\n*** Add File: first\n+new\n*** Update File: {name}\n@@\n-当前正文\n+changed\n*** End Patch"
        outcome = ApplyPatchTool(tmp_path).execute({"patch": patch, "expected_versions": {name: "absent"}})
    elif method == "write":
        outcome = WriteFileTool(tmp_path).execute({"path": name, "content": "changed", "expected_version": "absent"})
    else:
        outcome = EditFileTool(tmp_path).execute({"path": name, "old_string": "当前正文",
                                                  "new_string": "changed", "expected_version": "absent"})
    assert outcome.error_code == "STALE_VERSION" and outcome.effect_outcome == "not_started"
    assert "合并" in outcome.next_action
    read = _check_read_call(outcome, ReadFileTool(tmp_path, 4000), {"path": name})
    assert "当前正文" in read.output and "file_version=" in read.output
    assert path.read_text() == "当前正文\n" and not (tmp_path / "first").exists()


@pytest.mark.parametrize("method", ["list", "read", "edit", "command", "patch"])
def test_missing_target_gives_bounded_directory_call(tmp_path, method):
    path = "missing/file.txt"
    if method == "list":
        outcome = ListFilesTool(tmp_path, 50).execute({"path": path})
    elif method == "command":
        outcome = ShellTool(tmp_path).execute({"working_dir": "missing", "command": "echo should-not-run"})
    elif method == "edit":
        outcome = EditFileTool(tmp_path).execute({"path": path, "old_string": "x", "new_string": "y"})
    elif method == "patch":
        patch = f"*** Begin Patch\n*** Delete File: {path}\n*** End Patch"
        outcome = ApplyPatchTool(tmp_path).execute({"patch": patch})
    else:
        outcome = ReadFileTool(tmp_path, 4000).execute({"path": path})
    assert outcome.error_code == "PATH_NOT_FOUND", outcome.output
    _check_read_call(outcome, ListFilesTool(tmp_path, 50), {"path": ".", "max_depth": 1})
    assert "should-not-run" not in outcome.next_action
    assert not (tmp_path / "missing").exists()


def test_one_authorized_candidate_is_only_a_suggestion(tmp_path):
    path = tmp_path / "lesson.txt"
    path.write_text("第一页\n核对时才读取")
    tool = ReadFileTool(tmp_path, 4000)
    window = {"start_line": 2, "end_line": 2, "max_chars": 36}
    outcome = tool.execute({"path": "leson.txt", **window})
    assert outcome.error_code == "PATH_NOT_FOUND" and "核对时才读取" not in outcome.output
    assert "合并" not in outcome.next_action
    assert "核对时才读取" in _check_read_call(outcome, tool, {"path": str(path), **window}).output


def test_racing_read_restarts_at_the_same_path(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import filesystem_read_file

    path = tmp_path / "race.txt"
    path.write_text("读取前")
    tool = ReadFileTool(tmp_path, 4000)
    read = filesystem_read_file._ordinary_file_result

    def change_after_read(request):
        result = read(request)
        path.write_text("读取后已改动")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(filesystem_read_file, "_ordinary_file_result", change_after_read)
        outcome = tool.execute({"path": path.name})
    assert outcome.error_code == "STALE_VERSION" and "读取前" not in outcome.output
    assert "读取后已改动" in _check_read_call(outcome, tool, {"path": path.name}).output


@pytest.mark.parametrize(("window", "expected"), [
    ({"start_line": 4, "end_line": 4, "max_chars": 40}, {"start_line": 4, "end_line": 4, "max_chars": 40}),
    ({"offset": 9, "max_chars": 4}, {"offset": 9, "max_chars": 4}),
    ({"start_char": 9, "max_chars": 4}, {"offset": 9, "max_chars": 4}),
])
def test_stale_read_preserves_window_without_write_advice(tmp_path, monkeypatch, window, expected):
    from agent_py_agent.agent.tooling import filesystem_read_file

    path = tmp_path / "页.txt"
    path.write_text("首页\n二页\n三页\n原来内容\n尾页\n")
    tool = ReadFileTool(tmp_path, 4000)
    read = filesystem_read_file._ordinary_file_result

    def change_after_read(request):
        result = read(request)
        assert result.ok and "原来内容" in result.output
        path.write_text("首页\n二页\n三页\n更新内容\n尾页新增\n")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(filesystem_read_file, "_ordinary_file_result", change_after_read)
        stale = tool.execute({"path": path.name, **window})
    assert stale.error_code == "STALE_VERSION"
    reread = _check_read_call(stale, tool, {"path": path.name, **expected})
    assert "更新内容" in reread.output and "首页" not in reread.output and "尾页" not in reread.output
    assert "合并" not in stale.next_action and "写入" not in stale.next_action
