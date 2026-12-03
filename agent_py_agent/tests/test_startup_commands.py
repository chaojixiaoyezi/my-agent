"""startup_commands CLI 命令测试。

测试 daemon 命令和 startup recovery 相关功能。
"""
from __future__ import annotations

import json
from argparse import ArgumentParser
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.agent.startup_recovery import (
    ActiveWorkSummary,
    _detect_active_tasks,
    format_active_work_summary,
)


def _daemon_args(tmp_path: Path) -> MagicMock:
    args = MagicMock()
    args.capability_config = str(tmp_path / "capability.yaml")
    args.skill_dir = None
    args.apply = True
    args.start_runners = True
    args.planner = True
    args.interval = 0
    args.max_runners = 2
    args.limit = 7
    args.max_cycles = 1
    args.reviewer = "reviewer"
    args.note = "daemon note"
    args.instruction = "runner note"
    args.max_cards = 3
    args.no_probe = True
    args.take_over_by = "owner"
    args.locked_file = ["a.py"]
    args.force_lock = True
    return args


def _daemon_agent(tmp_path: Path) -> MagicMock:
    mock_report = MagicMock()
    mock_report.summary = {"total": 0}
    mock_agent = MagicMock()
    mock_agent.config.daemon_mutate_state = False
    mock_agent.config.daemon_start_runners = False
    mock_agent.config.daemon_runner_instruction = ""
    mock_agent.watch_subagents.return_value = mock_report
    mock_agent.subagents.workspace = tmp_path / "subs"
    return mock_agent


def _daemon_numbers(overrides: dict | None = None):
    from agent_py_agent.cli.daemon import DaemonNumberOptions

    data = {
        "interval": 60,
        "max_runners": 2,
        "limit": 10,
        "max_cycles": 5,
        "max_cards": 3,
    }
    data.update(overrides or {})
    return DaemonNumberOptions(**data)


class TestCmdDaemon:
    """测试 cmd_daemon 命令。"""

    def test_daemon_resolves_options(self, tmp_path: Path):
        """测试 daemon 选项解析。"""
        from agent_py_agent.cli.daemon import _resolve_daemon_options, cmd_daemon

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.capability_config = str(tmp_path / "capability.yaml")
        args.apply = False
        args.start_runners = False
        args.planner = False
        args.interval = 60
        args.max_runners = 1
        args.limit = 10
        args.max_cycles = 1  # 改为 1 避免持续运行
        args.reviewer = None
        args.note = None
        args.instruction = None
        args.max_cards = 0
        args.no_probe = False
        args.take_over_by = None
        args.locked_file = []
        args.force_lock = False
        args.skill_dir = None

        mock_agent = MagicMock()
        mock_agent.config.daemon_mutate_state = False
        mock_agent.config.daemon_start_runners = False
        mock_agent.config.daemon_runner_instruction = None

        # 直接测试 _resolve_daemon_options 函数
        options = _resolve_daemon_options(mock_agent, args)
        assert options.mutate_state is False
        assert options.interval == 60

    def test_cmd_daemon_passes_watch_params_bundle(self, tmp_path: Path):
        from agent_py_agent.agent.agent_core.orchestration.dispatch.params import WatchParams
        from agent_py_agent.cli.daemon import cmd_daemon

        args = _daemon_args(tmp_path)
        mock_agent = _daemon_agent(tmp_path)

        with (
            patch("agent_py_agent.cli.daemon.make_agent", return_value=mock_agent),
            patch("agent_py_agent.cli.daemon.load_capability_config", return_value=MagicMock()),
            patch("agent_py_agent.cli.daemon.make_capability_router", return_value=MagicMock()),
        ):
            assert cmd_daemon(args) == 0

        call_kwargs = mock_agent.watch_subagents.call_args.kwargs
        assert isinstance(call_kwargs["params"], WatchParams)
        assert call_kwargs["params"].start_runners is True
        assert call_kwargs["params"].advance is True
        assert call_kwargs["params"].max_runners == 2
        assert "apply" not in call_kwargs


@pytest.mark.parametrize(
    ("initial", "changed", "flags", "expected_attempts", "expected_dry_runs"),
    [
        pytest.param((True, True), (True, False), (), (1, 0), [False, False], id="disable-start"),
        pytest.param((True, True), "preapplied", (), (1, 0), [False, False], id="preapplied-disable-start"),
        pytest.param((True, True), (False, True), (), (1, 0), [False, True], id="disable-apply"),
        pytest.param((False, False), (True, True), (), (0, 1), [True, False], id="enable-both"),
        pytest.param((False, False), (True, True), ("--no-start-runners",), (0, 0), [True, False], id="explicit-no-start"),
        pytest.param((True, False), (True, True), ("--dry-run",), (0, 0), [True, True], id="explicit-dry-run"),
        pytest.param((True, True), (False, False), ("--apply", "--start-runners"), (1, 1), [False, False], id="explicit-apply-start"),
        pytest.param((True, False), (True, "flase"), (), (0, 0), [False, False], id="invalid-start"),
        pytest.param(
            (True, False), "preapplied-invalid-start", (), (0, 0), [False, False], id="preapplied-invalid-start",
        ),
        pytest.param((False, False), ("flase", True), (), (0, 0), [True, True], id="invalid-apply"),
        pytest.param(
            (True, False), (False, "flase"), ("--no-start-runners",), (0, 0), [False, True], id="override-invalid-start",
        ),
        pytest.param(
            (False, False), ("flase", True), ("--apply",), (0, 1), [False, False], id="override-invalid-apply",
        ),
        pytest.param((False, False), "malformed", (), (0, 0), [True, True], id="invalid-config"),
        pytest.param((False, False), None, (), (0, 0), [True, True], id="missing-config"),
    ],
)
def test_daemon_reloads_dispatch_plan_between_real_rounds(
    tmp_path, monkeypatch, initial, changed, flags, expected_attempts, expected_dry_runs,
):
    from agent_py_agent.agent.agent_core import parameters
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.live_switches import refresh_live_switches
    from agent_py_agent.cli import daemon
    from agent_py_agent.cli.subcommands_gateway import add_daemon_subcommand

    config_path = tmp_path / "agent.yaml"
    capability_path = tmp_path / "capability.yaml"
    capability_path.write_text("tool_program_enabled: false\n", encoding="utf-8")

    def write_config(mutate: bool | str, start: bool | str):
        config_path.write_text(
            "model_backend: echo\nrunner_timeout_seconds: 'off'\n"
            f"daemon_mutate_state: {str(mutate).lower()}\n"
            f"daemon_start_runners: {str(start).lower()}\n",
            encoding="utf-8",
        )

    write_config(*initial)
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    agent = SimpleAgent(load_config(config_path), workspace, defer_mcp_connect=True)
    tasks = [agent.subagents.create_run(goal="第一轮本地任务")]
    repo = agent.subagents.runtime_db

    def read_attempts(task):
        run = repo.agent_run_for_run_id(task.id)
        return repo.attempts_for_run(run["agent_run_id"])

    initial_attempts = [read_attempts(tasks[0])]

    def between_rounds(_interval, _stop_path):
        assert agent.subagents.load(tasks[0].id).runner_attempts == expected_attempts[0]
        tasks.append(agent.subagents.create_run(goal="第二轮本地任务"))
        initial_attempts.append(read_attempts(tasks[-1]))
        if changed is None:
            config_path.unlink()
        elif changed == "preapplied":
            write_config(True, False)
            assert "daemon_start_runners" in refresh_live_switches(agent.config, force=True)
        elif changed == "preapplied-invalid-start":
            write_config(False, "flase")
            refreshed = refresh_live_switches(agent.config, force=True)
            assert "daemon_mutate_state" in refreshed
            assert "daemon_start_runners" not in refreshed
        elif changed == "malformed":
            write_config(True, True)
            with config_path.open("a", encoding="utf-8") as config_file:
                config_file.write('daemon_runner_instruction: "unterminated\n')
            assert any(item.severity == "error" for item in load_config(config_path).config_parse_diagnostics)
            assert {"daemon_mutate_state", "daemon_start_runners"} <= refresh_live_switches(agent.config, force=True)
        else:
            write_config(*changed)
        return False

    parser = ArgumentParser()
    add_daemon_subcommand(parser.add_subparsers(required=True))
    args = parser.parse_args([
        "daemon", "--capability-config", str(capability_path), "--no-planner", "--no-probe",
        "--interval", "0", "--max-cycles", "2", *flags,
    ])
    monkeypatch.setattr(daemon, "make_agent", lambda _args: agent)
    monkeypatch.setattr(parameters, "_sleep_with_stop", between_rounds)
    assert daemon.cmd_daemon(args) == 0

    report_path = agent.subagents.workspace / "subagent_dispatch_watch_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert [(item["cycle"], item["dry_run"]) for item in report["records"]] == list(enumerate(expected_dry_runs, start=1))
    assert report["dry_run"] is all(expected_dry_runs)
    assert tuple(agent.subagents.load(task.id).runner_attempts for task in tasks) == expected_attempts
    for task, before, count in zip(tasks, initial_attempts, expected_attempts, strict=True):
        after = read_attempts(task)
        if count:
            assert sum(bool(row["ended_at"]) for row in after) == count
        else:
            assert after == before


@pytest.mark.parametrize(
    ("configured", "updated", "overrides", "expected_start", "error"),
    [
        pytest.param(
            ("true", "flase"), None, (None, None), None,
            "CONFIG_BOOLEAN_INVALID: daemon_start_runners", id="invalid-start",
        ),
        pytest.param(
            ("flase", "true"), None, (None, None), None,
            "CONFIG_BOOLEAN_INVALID: daemon_mutate_state", id="invalid-apply",
        ),
        pytest.param(
            ("true", '"unterminated'), None, (None, None), None, "CONFIG_PARSE_SCALAR", id="malformed",
        ),
        pytest.param(("flase", "flase"), None, (True, True), True, "", id="explicit-override"),
        pytest.param(("on", "off"), None, (None, None), False, "", id="accepted-aliases"),
        pytest.param(("true", "false"), ("true", "true"), (None, None), True, "", id="latest-validated-file"),
    ],
)
def test_daemon_validates_initial_execution_switches(
    tmp_path, monkeypatch, capsys, configured, updated, overrides, expected_start, error,
):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.live_switches import register_live_config
    from agent_py_agent.cli import daemon

    config_path = tmp_path / "agent.yaml"

    def write_config(mutate, start):
        config_path.write_text(
            f"daemon_mutate_state: {mutate}\ndaemon_start_runners: {start}\n", encoding="utf-8",
        )

    write_config(*configured)
    args = _daemon_args(tmp_path)
    args.apply, args.start_runners = overrides
    agent = _daemon_agent(tmp_path)
    agent.config = load_config(config_path)
    if updated:
        register_live_config(agent.config)
        write_config(*updated)
    monkeypatch.setattr(daemon, "make_agent", lambda _args: agent)
    monkeypatch.setattr(daemon, "load_capability_config", lambda _path: MagicMock())
    monkeypatch.setattr(daemon, "make_capability_router", lambda *_args: MagicMock())

    if error:
        assert daemon.cmd_daemon(args) == 2
        agent.watch_subagents.assert_not_called()
        assert error in capsys.readouterr().err
    else:
        assert daemon.cmd_daemon(args) == 0
        plan = agent.watch_subagents.call_args.kwargs["params"].execution_plan
        assert plan.mutate_state is True
        assert plan.start_runners is expected_start


def test_startup_recovery_preserves_active_task_detection_errors() -> None:
    agent = MagicMock()
    agent.subagents.board.build_board.side_effect = TypeError("bad board payload")
    summary = ActiveWorkSummary()

    _detect_active_tasks(agent, summary)
    text = format_active_work_summary(summary)

    assert summary.active_task_count == 0
    assert summary.detection_errors[0]["context"] == "startup_recovery.active_tasks"
    assert "状态读取有 1 个错误" in text
    assert "startup_recovery.active_tasks" in text


def test_gateway_startup_owns_stale_attempt_recovery() -> None:
    from agent_py_agent.cli.gateway_process import _recover_gateway_stale_attempts

    recover = MagicMock(return_value=["run-1", "run-2"])
    agent = MagicMock()
    agent.subagents.runtime_db.recover_stale_attempts = recover
    agent.subagents.runtime_db.unidentified_stale_attempts = MagicMock(return_value=[{"run_id": "run-legacy", "agent_run_id": "agentrun-x"}])

    result = _recover_gateway_stale_attempts(agent)

    assert result == {"run_ids": ["run-1", "run-2"], "count": 2, "error": None, "unidentified": ["run-legacy"]}
    recover.assert_called_once_with()


def test_gateway_stale_attempt_recovery_error_is_structured() -> None:
    from agent_py_agent.cli.gateway_process import _recover_gateway_stale_attempts

    agent = MagicMock()
    agent.subagents.runtime_db.recover_stale_attempts.side_effect = RuntimeError("broken")

    result = _recover_gateway_stale_attempts(agent)

    assert result["count"] == 0 and result["unidentified"] == []
    assert result["error"]["context"] == "gateway.startup.stale_attempts"


class TestResolveDaemonMaxRunners:
    """测试 _resolve_daemon_max_runners 辅助函数。"""

    def test_resolve_daemon_max_runners_auto(self):
        """测试 auto 值转换为 1。"""
        from agent_py_agent.cli.daemon import _resolve_daemon_max_runners

        result = _resolve_daemon_max_runners("auto")
        assert result == 1

    def test_resolve_daemon_max_runners_empty_string(self):
        """测试空字符串转换为 1。"""
        from agent_py_agent.cli.daemon import _resolve_daemon_max_runners

        result = _resolve_daemon_max_runners("")
        assert result == 1

    def test_resolve_daemon_max_runners_integer(self):
        """测试整数直接返回。"""
        from agent_py_agent.cli.daemon import _resolve_daemon_max_runners

        result = _resolve_daemon_max_runners(5)
        assert result == 5

    def test_resolve_daemon_max_runners_invalid_string(self):
        """测试无效字符串抛出异常。"""
        from agent_py_agent.cli.daemon import _resolve_daemon_max_runners

        with pytest.raises(ValueError):
            _resolve_daemon_max_runners("invalid")


class TestValidateDaemonNumbers:
    """测试 _validate_daemon_numbers 辅助函数。"""

    def test_validate_daemon_numbers_valid(self):
        """测试有效参数。"""
        from agent_py_agent.cli.daemon import _validate_daemon_numbers

        result = _validate_daemon_numbers(_daemon_numbers())
        assert result == ""

    def test_validate_daemon_numbers_negative_interval(self):
        """测试负数 interval。"""
        from agent_py_agent.cli.daemon import _validate_daemon_numbers

        result = _validate_daemon_numbers(_daemon_numbers({"interval": -1}))
        assert "不能小于 0" in result

    def test_validate_daemon_numbers_negative_max_runners(self):
        """测试负数 max_runners。"""
        from agent_py_agent.cli.daemon import _validate_daemon_numbers

        result = _validate_daemon_numbers(_daemon_numbers({"max_runners": -1}))
        assert "不能小于 0" in result

    def test_validate_daemon_numbers_negative_limit(self):
        """测试负数 limit。"""
        from agent_py_agent.cli.daemon import _validate_daemon_numbers

        result = _validate_daemon_numbers(_daemon_numbers({"limit": -1}))
        assert "不能小于 0" in result

    def test_validate_daemon_numbers_negative_max_cycles(self):
        """测试负数 max_cycles。"""
        from agent_py_agent.cli.daemon import _validate_daemon_numbers

        result = _validate_daemon_numbers(_daemon_numbers({"max_cycles": -1}))
        assert "不能小于 0" in result

    def test_validate_daemon_numbers_negative_max_cards(self):
        """测试负数 max_cards。"""
        from agent_py_agent.cli.daemon import _validate_daemon_numbers

        result = _validate_daemon_numbers(_daemon_numbers({"max_cards": -1}))
        assert "不能小于 0" in result


class TestResolveDaemonOptions:
    """测试 _resolve_daemon_options 函数。"""

    def test_resolve_daemon_options_start_runners_without_apply(self, tmp_path: Path):
        """测试 start_runners 必须和状态写回一起使用。"""
        from agent_py_agent.cli.daemon import _resolve_daemon_options

        mock_agent = MagicMock()
        mock_agent.config.daemon_mutate_state = False
        mock_agent.config.daemon_start_runners = True
        mock_agent.config.daemon_runner_instruction = None

        args = MagicMock()
        args.apply = False
        args.start_runners = True
        args.planner = None
        args.interval = None
        args.max_runners = None
        args.limit = None
        args.max_cycles = None
        args.max_cards = None
        args.reviewer = None
        args.instruction = None
        args.no_probe = False

        with pytest.raises(ValueError, match="必须和.*一起使用"):
            _resolve_daemon_options(mock_agent, args)
