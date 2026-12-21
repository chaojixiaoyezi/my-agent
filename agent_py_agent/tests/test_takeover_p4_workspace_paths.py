"""验证任务默认目录、工具原权限及抓取字段错误的真实运行行为。"""

import json
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.conversation.authority import (
    CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR,
)
from agent_py_agent.agent.tooling.registry_workspace import freeze_workspace_ref
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests._tool_runtime_harness import execute_approved_registry_test_call
from agent_py_agent.tests.test_tool_gateway_contract import _execute, _registry
from agent_py_agent.tests.test_web_fetch_ssrf import server  # noqa: F401


def _workspace(tmp_path):
    home_paths = ensure_my_agent_home(tmp_path / "home")
    owner = home_paths.owner_home_dir
    task = owner / "tasks" / "current"
    task.mkdir(parents=True, exist_ok=True)
    registry = _registry(owner, shell_output_max_chars=3000)
    registry.owner_scope_root = str(owner)
    agent = SimpleNamespace(
        tools=registry,
        home_paths=home_paths,
        subagents=SimpleNamespace(owner_scope_root=str(owner)),
        config=SimpleNamespace(access_mode="workspace-write"),
    )
    params = SimpleNamespace(
        context_scope="default", source="gateway", run_id="",
        task_attributes={
            "conversation_thread_id": "thread",
            "conversation_task_id": "task",
            "conversation_execution_cwd": str(owner),
            CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR: False,
            "run_workspace": {"task_root": str(task)},
        },
        write_boundary={},
    )
    return registry, agent, params, owner, task


def _pty_result(result):
    assert result.ok, result.output
    return json.loads(next(row for row in result.output.splitlines() if row.startswith("{")))


def test_shell_pty_and_relative_file_use_same_task_directory(tmp_path):
    registry, agent, params, owner, task = _workspace(tmp_path)
    boundary = write_boundary_with_runtime_ledger(agent, params)
    assert boundary["execution_cwd"] == str(task)
    created = _execute(registry, "write_file", {"path": "probe.txt", "content": "same directory"},
                       write_boundary=boundary)
    assert created.ok and (task / "probe.txt").read_text() == "same directory"
    assert not (owner / "probe.txt").exists()

    command = _execute(registry, "run_command", {"command": "pwd; cat probe.txt"}, write_boundary=boundary)
    assert command.ok and f"stdout={task}\nsame directory" in command.output, command.output
    explicit = _execute(registry, "run_command", {"command": "pwd", "working_dir": str(owner)},
                        write_boundary=boundary)
    assert explicit.ok and f"stdout={owner}\n" in explicit.output, explicit.output

    started = execute_approved_registry_test_call(
        registry, "terminal_session", {"action": "start", "command": "pwd; cat probe.txt"},
        write_boundary=boundary,
    )
    session = _pty_result(started)["session_id"]
    deadline = time.monotonic() + 10
    output = ""
    cursor = 0
    try:
        while time.monotonic() < deadline:
            row = _pty_result(_execute(registry, "terminal_session",
                                        {"action": "read", "session_id": session, "cursor": cursor},
                                        write_boundary=boundary))
            output += row["output"]
            cursor = row["cursor"]
            if row["status"] == "exited" and "same directory" in output:
                assert row["exit_code"] == 0, row
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"PTY 未报告退出或未排空输出：{output!r}")
        assert f"{task}\r\n" in output, output
    finally:
        _pty_result(execute_approved_registry_test_call(
            registry, "terminal_session", {"action": "close", "session_id": session},
            write_boundary=boundary,
        ))


@pytest.mark.parametrize("kind", ["explicit-project", "explicit-home", "boundary-home", "managed-child", "frozen", "missing", "foreign"])
def test_default_task_cwd_keeps_structural_authority(tmp_path, kind):
    registry, agent, params, owner, task = _workspace(tmp_path)
    project = owner / "project"
    project.mkdir()
    expected = owner
    if kind in {"explicit-project", "explicit-home"}:
        expected = project if kind == "explicit-project" else owner
        params.task_attributes["conversation_execution_cwd"] = str(expected)
        params.task_attributes[CONVERSATION_EXECUTION_WORKSPACE_EXPLICIT_ATTR] = True
    elif kind == "boundary-home":
        params.write_boundary["execution_cwd"] = str(owner)
    elif kind in {"managed-child", "frozen"}:
        expected = project
        params.write_boundary["execution_cwd"] = str(project)
        if kind == "managed-child":
            params.context_scope = "task_local"
        else:
            params.write_boundary["workspace_ref"] = freeze_workspace_ref(project).to_record()
    elif kind == "missing":
        task.rmdir()
    else:
        foreign = tmp_path / "other-owner"
        foreign.mkdir()
        task.rmdir()
        task.symlink_to(foreign, target_is_directory=True)

    boundary = write_boundary_with_runtime_ledger(agent, params)
    result = _execute(registry, "run_command", {"command": "pwd"}, write_boundary=boundary)
    assert result.ok and f"stdout={expected}\n" in result.output, result.output


@pytest.mark.parametrize("selection", ["ordinary", "explicit_protected", "promoted_protected", "declared_readonly"])
def test_archived_run_does_not_grant_a_new_working_directory(tmp_path, selection):
    registry, agent, params, owner, _ = _workspace(tmp_path)
    runs = agent.home_paths.owner_runs_dir
    archive = runs / "day" / "original-run"
    archive.mkdir(parents=True)
    params.source = "run"
    params.task_attributes = {"run_workspace": {"task_root": str(archive)}}
    if selection == "explicit_protected":
        params.write_boundary["execution_cwd"] = str(archive)
    elif selection == "promoted_protected":
        params.task_attributes.update(conversation_task_id="task", conversation_thread_id="thread")
    elif selection == "declared_readonly":
        params.write_boundary["forbidden_write_roots"] = [str(owner)]

    boundary = write_boundary_with_runtime_ledger(agent, params)
    assert str(runs) in boundary["forbidden_write_roots"]
    assert boundary["allowed_write_roots"] == [str(owner)]

    def write(path):
        return _execute(registry, "write_file", {"path": str(path), "content": "进展"}, write_boundary=boundary)

    result = write("scoped-proof.txt")
    if selection == "ordinary":
        assert result.ok and (owner / "scoped-proof.txt").read_text() == "进展"
    else:
        assert result.error_code == "WRITE_FORBIDDEN" and not result.handler_executed
        assert not (owner / "scoped-proof.txt").exists()
    assert not (archive / "scoped-proof.txt").exists()
    denied = write(archive / "forbidden.txt")
    assert denied.error_code == "WRITE_FORBIDDEN" and not denied.handler_executed
    assert not (archive / "forbidden.txt").exists()


def test_web_fetch_field_errors_precede_real_loopback_io(tmp_path, server):  # noqa: F811
    registry = _registry(tmp_path)
    url = f"http://127.0.0.1:{server.server_address[1]}/page"
    boundary = {"allowed_private_hosts": ["127.0.0.1"]}
    for arguments, field in (
        ({"url": "invalid"}, "url"),
        ({"urls": [url, "invalid"]}, "urls"),
        ({"urls": []}, "urls"),
        ({"urls": [f"{url}?page={index}" for index in range(17)]}, "urls"),
        ({"url": url, "headers": {"Accept": []}}, "headers"),
        ({"urls": [url], "credential_ref": "wire-reference"}, "credential_ref"),
    ):
        invalid = _execute(registry, "web_fetch", arguments, write_boundary=boundary)
        assert invalid.error_code == "TOOL_INVALID_ARGUMENTS" and invalid.effect_outcome == "not_started"
        fields = invalid.metadata["handler_details"]["invalid_argument"]
        assert fields["field"] == field and fields["expected"], invalid
        assert not server.request_paths

    fetched = _execute(registry, "web_fetch", {"urls": [url], "mode": "extract"}, write_boundary=boundary)
    assert fetched.ok and server.request_paths == ["/page"], fetched.output


def test_web_fetch_post_response_fault_is_not_an_argument_rejection(tmp_path, server, monkeypatch):  # noqa: F811
    registry = _registry(tmp_path)
    url = f"http://127.0.0.1:{server.server_address[1]}/page"

    def fail_page_projection(*_args):
        raise ValueError("isolated page projection failure")

    monkeypatch.setattr("agent_py_agent.agent.tooling.web_fetch_tools.page_payload_from_response", fail_page_projection)
    result = _execute(registry, "web_fetch", {"urls": [url]},
                      write_boundary={"allowed_private_hosts": ["127.0.0.1"]})
    assert server.request_paths == ["/page"]
    assert result.handler_executed and result.error_code == "TOOL_RUNTIME_ERROR"
    assert result.effect_outcome == "failed"
    assert result.metadata["handler_details"]["http_response_received"] is True
    assert "isolated page projection failure" in result.output
