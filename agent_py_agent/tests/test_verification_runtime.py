from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from agent_py_agent.agent.tooling.runtime_contracts import (
    ToolCall,
    ToolResult,
    ToolSuccessFacts,
)
from agent_py_agent.agent.verification.repository import (
    VerificationContext,
    VerificationEvidenceRepository,
)
from agent_py_agent.agent.verification.runtime import record_tool_verification


def _agent(tmp_path: Path, *, owner: str = "owner-a") -> tuple[SimpleNamespace, Path, Path]:
    project = tmp_path / f"project-{owner}"
    owner_home = tmp_path / owner
    (project / ".git").mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\naddopts = '-q'\n",
        encoding="utf-8",
    )
    params = SimpleNamespace(
        context_scope="default",
        task_id="child-task",
        task_attributes={
            "conversation_thread_id": "thread-1",
            "conversation_task_id": "root-task",
        },
    )
    agent = SimpleNamespace(
        root=project,
        home_paths=SimpleNamespace(
            owner_id=f"providers/feishu/users/{owner}",
            owner_home_dir=str(owner_home),
        ),
        _current_run_params=params,
        _current_run_task_workspace=str(project),
        _current_request_id="request-1",
    )
    return agent, project, owner_home


def _call(tool: str, arguments: dict[str, object]) -> ToolCall:
    return ToolCall(
        call_id="call-1",
        tool_name=tool,
        arguments=arguments,
        source_protocol="native",
        schema_hash="sha256:" + "0" * 64,
        run_id="child-run",
        turn_id="turn-1",
        attempt_id="attempt-1",
    )


def _success(call: ToolCall, output: str, handler_metadata: dict[str, object]) -> ToolResult:
    return ToolResult.succeeded(
        call,
        output,
        facts=ToolSuccessFacts(metadata={"handler_details": handler_metadata}),
    )


def test_runtime_records_child_test_under_structured_root_task(tmp_path: Path):
    agent, project, owner_home = _agent(tmp_path)
    call = _call("run_command", {"command": "pytest -q", "working_dir": str(project)})
    result = _success(
        call,
        "24 passed",
        {
            "process": {"status": "exited", "return_code": 0, "command_succeeded": True},
        },
    )

    result = record_tool_verification(agent, call, result)

    fact = result.metadata["handler_details"]["verification_evidence"]
    repository = VerificationEvidenceRepository(owner_home)
    context = VerificationContext("providers/feishu/users/owner-a", "thread-1", "root-task")
    assert (fact["status"], fact["scope"]) == ("passed", "full")
    assert repository.status(context, root=project)["status"] == "passed"


def test_successful_file_write_makes_same_root_task_evidence_stale(tmp_path: Path):
    agent, project, owner_home = _agent(tmp_path)
    test_call = _call("run_command", {"command": "pytest", "working_dir": str(project)})
    test_result = _success(
        test_call,
        "24 passed",
        {"process": {"status": "exited", "return_code": 0}},
    )
    test_result = record_tool_verification(agent, test_call, test_result)
    changed = project / "app.py"
    changed.write_text("print('changed')\n", encoding="utf-8")
    write_call = _call("edit_file", {"path": str(changed)})
    write_result = _success(
        write_call,
        "edited",
        {"path": str(changed), "target_path": str(changed)},
    )

    write_result = record_tool_verification(agent, write_call, write_result)

    repository = VerificationEvidenceRepository(owner_home)
    context = VerificationContext("providers/feishu/users/owner-a", "thread-1", "root-task")
    state = write_result.metadata["handler_details"]["verification_state"][0]
    assert state["status"] == "stale"
    assert state["last_verification_id"] == test_result.metadata["handler_details"][
        "verification_evidence"
    ]["id"]
    assert state["last_verification_status"] == "passed"
    assert repository.status(context, root=project)["status"] == "stale"


def test_failed_write_and_arbitrary_command_do_not_change_evidence(tmp_path: Path):
    agent, project, owner_home = _agent(tmp_path)
    arbitrary_call = _call("run_command", {"command": "echo hello", "working_dir": str(project)})
    arbitrary = _success(
        arbitrary_call,
        "hello",
        {"process": {"status": "exited", "return_code": 0}},
    )
    failed_call = _call("edit_file", {"path": str(project / "missing.py")})
    failed_write = ToolResult.failed(
        failed_call,
        "missing",
        error_code="PATH_NOT_FOUND",
        failure_stage="execution",
    )

    arbitrary = record_tool_verification(agent, arbitrary_call, arbitrary)
    failed_write = record_tool_verification(agent, failed_call, failed_write)

    repository = VerificationEvidenceRepository(owner_home)
    context = VerificationContext("providers/feishu/users/owner-a", "thread-1", "root-task")
    assert "verification_evidence" not in arbitrary.metadata.get("handler_details", {})
    assert "verification_state" not in failed_write.metadata.get("handler_details", {})
    assert repository.status(context, root=project)["status"] == "unverified"


def test_runtime_records_a_cd_prefixed_test_run_at_the_cd_target(tmp_path: Path):
    agent, project, owner_home = _agent(tmp_path)
    call = _call("run_command", {"command": f"cd {project} && python3 -m pytest tests/ -v 2>&1"})
    result = _success(call, "1 failed", {"process": {"status": "exited", "return_code": 1, "command_succeeded": False}})

    result = record_tool_verification(agent, call, result)

    fact = result.metadata["handler_details"]["verification_evidence"]
    assert (fact["status"], fact["root"]) == ("failed", str(project.resolve()))


def test_runtime_records_every_segment_of_a_passing_and_chain(tmp_path: Path):
    agent, project, owner_home = _agent(tmp_path)
    (project / "Makefile").write_text("test:\n\tpytest -q\n\nlint:\n\tpyflakes .\n", encoding="utf-8")
    call = _call("run_command", {"command": "make test && make lint", "working_dir": str(project)})
    result = _success(call, "ok", {"process": {"status": "exited", "return_code": 0, "command_succeeded": True}})

    result = record_tool_verification(agent, call, result)

    details = result.metadata["handler_details"]
    chain = details["verification_evidence_chain"]
    assert [row["canonical_command"] for row in chain] == ["make test", "make lint"]
    assert details["verification_evidence"] == chain[-1], "单条字段保持为最后一条，形状不变"
    assert len({row["id"] for row in chain}) == 2 and all(row["status"] == "passed" for row in chain)


def test_piped_or_semicolon_test_runs_are_explained_but_never_recorded(tmp_path: Path):
    # 2026-09-27 真实运行：my-agent 的每条 pytest 都接了 `2>&1 | tail -N` 或用 ; 串联，返回码不属于 pytest，
    # 不能计入证据；但必须给出结构化“未计入”事实，模型才知道去掉管道重跑。
    from agent_py_agent.agent.tooling.runtime_facts import render_tool_runtime_facts

    agent, project, _owner_home = _agent(tmp_path)
    for command in (
        f"cd {project} && python3 -m pytest tests/test_a.py -q 2>&1 | tail -5",
        "pytest -q; echo done",
        "pytest -q || true",
        "./scripts/other.sh && pytest -q & wait",
    ):
        call = _call("run_command", {"command": command, "working_dir": str(project)})
        result = _success(call, "1 failed", {"process": {"status": "exited", "return_code": 0}})
        details = record_tool_verification(agent, call, result).metadata["handler_details"]
        assert "verification_evidence" not in details, command
        skipped = details["verification_skipped"]
        assert (skipped["status"], skipped["reason"], skipped["canonical_commands"]) == (
            "not_recorded", "exit_status_hidden", ["pytest"]), command
        assert "verification_skipped" in render_tool_runtime_facts(details)


def test_skip_fact_only_names_verifiers_whose_exit_status_was_hidden(tmp_path: Path):
    agent, project, _owner_home = _agent(tmp_path)
    exited = {"process": {"status": "exited", "return_code": 0}}
    for command in ("grep -rn foo . | head -5", "echo hi; ls"):
        call = _call("run_command", {"command": command, "working_dir": str(project)})
        details = record_tool_verification(agent, call, _success(call, "", exited)).metadata.get("handler_details", {})
        assert "verification_skipped" not in details and "verification_evidence" not in details, command
    quoted = _call("run_command", {"command": 'pytest -k "a|b" -q', "working_dir": str(project)})
    details = record_tool_verification(agent, quoted, _success(quoted, "ok", exited)).metadata["handler_details"]
    assert details["verification_evidence"]["status"] == "passed" and "verification_skipped" not in details
    cancelled = _call("run_command", {"command": "pytest -q | tail -3", "working_dir": str(project)})
    details = record_tool_verification(
        agent, cancelled, _success(cancelled, "", {"process": {"status": "cancelled"}})).metadata["handler_details"]
    assert "verification_skipped" not in details


def test_quoted_separators_are_not_reported_as_a_hidden_exit_status(tmp_path: Path):
    # Codex 复核（2026-09-27）：原分类器用正则切 ;，引号参数里的 ; 也会让整条命令不计入；这时外层并没有管道或 ;，
    # 不能谎称“返回码被掩盖”。只有 && 串联同样不算掩盖。
    agent, project, _owner_home = _agent(tmp_path)
    exited = {"process": {"status": "exited", "return_code": 0}}
    for command in ('pytest --junitxml="checks;a.xml" -q', 'pytest --junitxml="a;b" -q && pytest -q'):
        call = _call("run_command", {"command": command, "working_dir": str(project)})
        details = record_tool_verification(agent, call, _success(call, "ok", exited)).metadata.get("handler_details", {})
        assert "verification_skipped" not in details, command
    piped = _call("run_command", {"command": 'pytest --junitxml="a;b" -q | tail -3', "working_dir": str(project)})
    details = record_tool_verification(agent, piped, _success(piped, "ok", exited)).metadata["handler_details"]
    assert details["verification_skipped"]["canonical_commands"] == ["pytest"]


def test_whole_quoted_or_escaped_separators_are_not_outer_operators(tmp_path: Path):
    # Codex 复核第二轮（2026-09-27）：posix shlex 去掉引号后 `";"` 的记号值就是 ;，与外层分号无法区分；
    # 判断前先遮住引号片段与转义字符。重定向 &> 也不是后台。
    agent, project, _owner_home = _agent(tmp_path)
    exited = {"process": {"status": "exited", "return_code": 0}}
    for command in ('pytest --junitxml ";" -q', r"pytest -q \;", "pytest -q &> log.txt"):
        call = _call("run_command", {"command": command, "working_dir": str(project)})
        details = record_tool_verification(agent, call, _success(call, "ok", exited)).metadata.get("handler_details", {})
        assert "verification_skipped" not in details, command
    piped = _call("run_command", {"command": "pytest --junitxml ';' -q | tail -3", "working_dir": str(project)})
    details = record_tool_verification(agent, piped, _success(piped, "ok", exited)).metadata["handler_details"]
    assert details["verification_skipped"]["canonical_commands"] == ["pytest"]



def test_tool_verification_can_commit_for_another_owner_during_a_slow_transaction(tmp_path, monkeypatch):
    first, first_project, first_home = _agent(tmp_path, owner="slow")
    other, other_project, other_home = _agent(tmp_path, owner="independent")
    slow_opened = Event()
    release = Event()
    original_connect = VerificationEvidenceRepository._connect

    def slow_connect(repository):
        connection = original_connect(repository)
        if repository.owner_root == first_home.resolve():
            slow_opened.set()
            if not release.wait(timeout=10):
                connection.close()
                raise AssertionError("test did not release the slow evidence connection")
        return connection

    def verify(agent, project):
        call = _call("run_command", {"command": "pytest -q", "working_dir": str(project)})
        result = _success(call, "24 passed", {"process": {"status": "exited", "return_code": 0,
                                                          "command_succeeded": True}})
        return record_tool_verification(agent, call, result).metadata["handler_details"]["verification_evidence"]

    monkeypatch.setattr(VerificationEvidenceRepository, "_connect", slow_connect)
    with ThreadPoolExecutor(2) as workers:
        pending = workers.submit(verify, first, first_project)
        try:
            assert slow_opened.wait(timeout=5)
            separate = workers.submit(verify, other, other_project)
            assert separate.result(timeout=5)["status"] == "passed"
            assert not pending.done()
        finally:
            release.set()
        assert pending.result(timeout=5)["status"] == "passed"

    assert VerificationEvidenceRepository(other_home).status(
        VerificationContext("providers/feishu/users/independent", "thread-1", "root-task"),
        root=other_project,
    )["status"] == "passed"
