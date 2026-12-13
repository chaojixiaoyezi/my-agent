from __future__ import annotations

"""LLM: tests for CLI parser module.

给人看的解释：
测试 CLI 参数解析器的命令注册、参数解析和子命令路由功能。
"""

import argparse
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def test_module_help_keeps_gateway_and_local_handlers_unloaded():
    script = """
import runpy
import sys

sys.argv = ['my-agent', 'gateway', '--help']
try:
    runpy.run_module('agent_py_agent', run_name='__main__')
except SystemExit as exc:
    assert exc.code == 0
else:
    raise AssertionError("argparse did not exit")
assert 'agent_py_agent.cli.gateway_client' not in sys.modules
assert 'agent_py_agent.cli.local_commands' not in sys.modules
assert 'agent_py_agent.agent.capability.router' not in sys.modules
assert 'agent_py_agent.agent.capability.skill_proposals' not in sys.modules
assert 'agent_py_agent.agent.capability.skill_learning_store' not in sys.modules
assert 'agent_py_agent.agent.memory_api' not in sys.modules
assert 'agent_py_agent.agent.adapter.feishu_app_registration' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "usage: my-agent gateway" in result.stdout


class TestBuildParser:
    """测试 build_parser 构建的解析器。"""

    def test_parser_creates_without_error(self) -> None:
        """测试解析器能成功创建。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        assert isinstance(parser, argparse.ArgumentParser)
        assert parser.prog == "my-agent"

    def test_default_command_is_cmd_default(self) -> None:
        """测试未指定命令时的默认处理函数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        defaults = parser._defaults
        assert "func" in defaults
        assert defaults["func"].__name__ == "cmd_default"

    def test_parser_has_global_config_argument(self) -> None:
        """测试全局 --config 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["--config", "/path/to/config.yaml"])
        assert args.config == "/path/to/config.yaml"

    def test_default_config_honors_process_environment(self) -> None:
        """裸 TUI 与 Gateway service 必须共享 MY_AGENT_CONFIG 默认路径。"""
        from agent_py_agent.cli.parser import build_interactive_parser

        with patch.dict("os.environ", {"MY_AGENT_CONFIG": "/tmp/testbox-agent.yaml"}):
            args = build_interactive_parser().parse_args(["chat"])

        assert args.config == "/tmp/testbox-agent.yaml"

    def test_explicit_config_overrides_process_environment(self) -> None:
        """用户显式 --config 始终高于进程环境默认值。"""
        from agent_py_agent.cli.parser import build_interactive_parser

        with patch.dict("os.environ", {"MY_AGENT_CONFIG": "/tmp/testbox-agent.yaml"}):
            args = build_interactive_parser().parse_args(
                ["--config", "/tmp/one-shot.yaml", "chat"]
            )

        assert args.config == "/tmp/one-shot.yaml"

    def test_gateway_service_uses_same_environment_default(self) -> None:
        """生成常驻服务时不得再实现另一套配置默认路径。"""
        from agent_py_agent.cli.gateway_service import _get_config_path

        with patch.dict("os.environ", {"MY_AGENT_CONFIG": "/tmp/testbox-agent.yaml"}):
            assert _get_config_path() == "/tmp/testbox-agent.yaml"

    def test_default_config_path_reads_environment_at_each_call(self, monkeypatch):
        from pathlib import Path

        import agent_py_agent
        from agent_py_agent.agent.common.config_paths import DEFAULT_CONFIG, default_config_path
        from agent_py_agent.cli import bootstrap

        assert bootstrap.default_config_path is default_config_path
        assert bootstrap.DEFAULT_CONFIG is DEFAULT_CONFIG
        monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
        assert default_config_path() == Path(agent_py_agent.__file__).resolve().parent / "config" / "agent_config.yaml"
        monkeypatch.setenv("MY_AGENT_CONFIG", "  ~/first.yaml  ")
        assert default_config_path() == Path("~/first.yaml").expanduser()
        monkeypatch.setenv("MY_AGENT_CONFIG", "relative/next.yaml")
        assert default_config_path() == Path("relative/next.yaml")
        monkeypatch.setenv("MY_AGENT_CONFIG", "   ")
        assert default_config_path() == DEFAULT_CONFIG

    def test_bootstrap_config_path_import_does_not_load_runtime(self):
        import subprocess
        import sys
        from pathlib import Path

        code = """
import sys
from agent_py_agent.cli import bootstrap
from agent_py_agent.agent.common.config_paths import default_config_path
assert bootstrap.default_config_path is default_config_path
for module in sys.modules:
    assert not module.startswith(('agent_py_agent.agent.settings', 'agent_py_agent.agent.core',
                                  'agent_py_agent.agent.backends', 'agent_py_agent.agent.gateway_parts'))
"""
        result = subprocess.run([sys.executable, "-B", "-c", code],
            cwd=Path.cwd(), capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr

    def test_parser_has_subparsers(self) -> None:
        """测试解析器包含子命令解析器。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        assert parser._subparsers is not None

    def test_bare_invocation_uses_fast_fresh_chat_route(self) -> None:
        from agent_py_agent.cli.parser import _interactive_argv, _interactive_command

        assert _interactive_command([]) == "chat"
        assert _interactive_argv([], "chat") == ["chat"]
        assert _interactive_argv(["--config", "/tmp/config.yaml"], "chat") == [
            "--config",
            "/tmp/config.yaml",
            "chat",
        ]

    def test_unknown_command_still_uses_full_parser(self) -> None:
        from agent_py_agent.cli.parser import _interactive_command

        assert _interactive_command(["command-that-does-not-exist"]) == ""
        assert _interactive_command(["timeline"]) == ""

    def test_status_uses_builtin_read_only_route(self) -> None:
        from agent_py_agent.cli.parser import _interactive_command

        assert _interactive_command(["--config", "/tmp/config.yaml", "status", "--json"]) == "status"

    def test_main_bare_invocation_dispatches_lazy_chat_handler(self) -> None:
        from agent_py_agent.cli.parser import main

        with patch(
            "agent_py_agent.cli.chat_command_parser._cmd_chat",
            return_value=0,
        ) as handler:
            assert main([]) == 0

        args = handler.call_args.args[0]
        assert args.command == "chat"
        assert args.gateway is True


class TestSubcommandRegistration:
    """测试子命令注册。"""

    def test_status_subcommand_registered(self) -> None:
        """测试 status 子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        # 通过解析命令来验证子命令存在
        args = parser.parse_args(["status"])
        assert args.command == "status"

    def test_run_subcommand_registered(self) -> None:
        """测试 run 子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["run", "test"])
        assert args.command == "run"

    def test_chat_subcommand_registered(self) -> None:
        """测试 chat 子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["chat"])
        assert args.command == "chat"

    def test_subagents_subcommand_registered(self) -> None:
        """测试 subagents 子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["subagents"])
        assert args.command == "subagents"

    def test_gateway_subcommand_registered(self) -> None:
        """测试 gateway 子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["gateway"])
        assert args.command == "gateway"

    def test_memory_subcommands_registered(self) -> None:
        """测试 memory 相关子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["memory-route", "test"])
        assert args.command == "memory-route"

    def test_task_subcommands_registered(self) -> None:
        """测试 task 相关子命令已注册。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["task-show", "task-123"])
        assert args.command == "task-show"

    def test_real_e2e_harness_is_not_registered_in_production_parser(self) -> None:
        """专项验收 harness 不得出现在正式用户 CLI。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["real-e2e"])

    def test_local_repair_commands_accept_explicit_workspace_root(self) -> None:
        """诊断和重建必须能明确绑定常驻服务使用的工作区。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        doctor = parser.parse_args(["local-doctor", "--workspace-root", "/srv/my-agent"])
        rebuild = parser.parse_args(["local-rebuild", "--workspace-root", "/srv/my-agent"])
        assert doctor.workspace_root == "/srv/my-agent"
        assert rebuild.workspace_root == "/srv/my-agent"


class TestRunSubcommand:
    """测试 run 子命令参数解析。"""

    def test_run_with_prompt(self) -> None:
        """测试 run 子命令的基本解析。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["run", "测试 prompt"])
        assert args.prompt == "测试 prompt"
        assert args.func is not None

    def test_run_with_save_flag(self) -> None:
        """测试 run 子命令的 --save 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["run", "test", "--save"])
        assert args.save is True

    def test_run_with_no_save_flag(self) -> None:
        """测试 run 子命令的 --no-save 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["run", "test", "--no-save"])
        assert args.save is False

    def test_run_with_inject(self) -> None:
        """测试 run 子命令的 --inject 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["run", "test", "--inject", "额外内容"])
        assert args.inject == ["额外内容"]

    def test_run_with_multiple_injects(self) -> None:
        """测试 run 子命令的多个 --inject 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["run", "test", "--inject", "内容1", "--inject", "内容2"])
        assert args.inject == ["内容1", "内容2"]


class TestStatusSubcommand:
    """测试 status 子命令参数解析。"""

    def test_status_default_limit(self) -> None:
        """测试 status 默认 limit 由运行配置解析。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["status"])
        assert args.limit is None

    def test_status_with_limit(self) -> None:
        """测试 status 自定义 limit。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["status", "--limit", "10"])
        assert args.limit == 10

    def test_status_with_recent(self) -> None:
        """测试 status 的 --recent 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["status", "--recent"])
        assert args.recent is True


class TestChatSubcommand:
    """测试 chat 子命令参数解析。"""

    def test_chat_default_memory_limit(self) -> None:
        """测试 chat 默认 memory-limit 由运行配置解析。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["chat"])
        assert args.memory_limit is None

    def test_chat_with_no_save(self) -> None:
        """测试 chat 的 --no-save 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["chat", "--no-save"])
        assert args.no_save is True

    def test_chat_with_gateway(self) -> None:
        """测试 chat 的 --gateway 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["chat", "--gateway"])
        assert args.gateway is True

    def test_chat_uses_gateway_by_default_and_direct_is_explicit(self) -> None:
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        assert parser.parse_args(["chat"]).gateway is True
        assert parser.parse_args(["chat", "--direct"]).gateway is False


class TestDispatchSubcommand:
    """测试 subagents-dispatch 子命令参数解析。"""

    def test_dispatch_default_dry_run(self) -> None:
        """测试 dispatch 默认 dry-run 模式。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["subagents-dispatch"])
        assert args.apply is False

    def test_dispatch_with_apply(self) -> None:
        """测试 dispatch 的 --apply 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["subagents-dispatch", "--apply"])
        assert args.apply is True

    def test_dispatch_with_max_runners(self) -> None:
        """测试 dispatch 的 --max-runners 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["subagents-dispatch", "--max-runners", "5"])
        assert args.max_runners == 5

    def test_dispatch_with_planner(self) -> None:
        """测试 dispatch 的 --planner 参数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args(["subagents-dispatch", "--planner"])
        assert args.planner is True


class TestParserDefaults:
    """测试解析器的默认值配置。"""

    def test_parser_missing_command_uses_default(self) -> None:
        """测试未提供命令时使用默认函数。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        args = parser.parse_args([])
        assert args.command is None

    def test_parser_unknown_command_error(self) -> None:
        """测试未知命令时的错误处理。"""
        from agent_py_agent.cli.parser import build_parser

        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["unknown-command"])


def test_builtin_gateway_status_skips_configured_plugin_factory(tmp_path, monkeypatch, capsys):
    from agent_py_agent.cli import gateway_start_command, gateway_status_command
    from agent_py_agent.cli.parser import main

    receipt = tmp_path / "plugin-called"
    plugin = tmp_path / "status_route_test_plugin.py"
    plugin.write_text(
        "from pathlib import Path\n"
        "class Plugin:\n"
        "    name = 'status-route-test'\n"
        "    version = '1'\n"
        "    def register_tools(self, registry): pass\n"
        "    def register_commands(self, registry): pass\n"
        "    def register_memory_sources(self, registry): pass\n"
        "def factory():\n"
        f"    Path({str(receipt)!r}).write_text('called', encoding='utf-8')\n"
        "    return Plugin()\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.yaml"
    config.write_text(
        'model_backend: echo\nextension_plugins: ["status_route_test_plugin:factory"]\n', encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    status = MagicMock(return_value=0)
    start = MagicMock(return_value=0)
    # RF-W6：status 路由直达轻量模块（不再经 gateway_process）。
    monkeypatch.setattr(gateway_status_command, "cmd_gateway_status", status)
    monkeypatch.setattr(gateway_start_command, "cmd_gateway_start", start)

    root_args = ["--config", str(config), "--plain"]
    assert main([*root_args, "gateway", "status"]) == 0
    args = status.call_args.args[0]
    assert args.config == str(config) and args.gateway_command == "status"
    assert args.plain and not args.app_scrollback
    assert not receipt.exists()

    assert main([*root_args, "gateway", "status", "--help"]) == 0
    assert "gateway status" in capsys.readouterr().out
    assert main([*root_args, "gateway", "status", "--invalid-option"]) == 2
    assert "unrecognized arguments: --invalid-option" in capsys.readouterr().err
    status.assert_called_once()
    assert not receipt.exists()

    assert main([*root_args, "gateway", "start"]) == 0
    start.assert_called_once()
    assert receipt.read_text(encoding="utf-8") == "called"
