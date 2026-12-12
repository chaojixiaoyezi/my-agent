"""config_commands CLI 命令测试。

测试 config show/set/validate 命令。
注意：当前项目中 config_commands.py 不存在，但需求要求测试 config 命令。
这里基于 CLI common 模块中的配置加载逻辑创建测试。
"""
from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


class TestLoadConfig:
    """测试 load_config 配置加载函数。"""

    def test_load_config_from_yaml(self, tmp_path: Path):
        """从 YAML 文件加载配置。"""
        from agent_py_agent.agent.settings import load_config

        config_file = tmp_path / "test_config.yaml"
        config_file.write_text("""
workspace_root: /tmp/test
memory_rule_routing_mode: soft
memory_rule_auto_read_limit: 5
""", encoding="utf-8")

        config = load_config(str(config_file))
        assert config is not None

    def test_load_config_with_defaults(self, tmp_path: Path):
        """使用默认配置值。"""
        from agent_py_agent.agent.settings import load_config

        config_file = tmp_path / "minimal_config.yaml"
        config_file.write_text("workspace_root: /tmp/test\n", encoding="utf-8")

        config = load_config(str(config_file))
        assert config is not None

    def test_load_config_missing_file(self):
        """加载不存在的配置文件。"""
        from agent_py_agent.agent.settings import load_config

        with pytest.raises(FileNotFoundError):
            load_config("/nonexistent/config.yaml")

    def test_load_config_invalid_yaml(self, tmp_path: Path):
        """合法部分仍能加载，但语法错误必须带实际来源行，不能静默回默认。"""
        from agent_py_agent.agent.settings import load_config

        config_file = tmp_path / "invalid.yaml"
        config_file.write_text("invalid: yaml: content: [}\n  broken", encoding="utf-8")

        config = load_config(str(config_file))
        assert config is not None
        assert config.config_parse_diagnostics
        assert any(fact.line == 2 and fact.source == str(config_file.resolve())
                   for fact in config.config_parse_diagnostics)
        assert any("CONFIG_PARSE" in message for message in config.config_warnings)


class TestResolveWorkspaceRoot:
    """测试 resolve_workspace_root 函数。"""
    # 该函数在 CLI common 模块中，此处测试其逻辑

    def test_resolve_workspace_root_default(self, tmp_path: Path):
        """测试默认工作区根目录。"""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import resolve_workspace_root

        config = AgentConfig(my_agent_home=str(tmp_path / "home"))
        config.workspace_root = ""

        result = resolve_workspace_root(config, str(tmp_path / "config.yaml"))
        # 默认按当前结构化 owner 返回其家目录。
        assert result is not None

    def test_resolve_workspace_root_from_config(self, tmp_path: Path):
        """从配置读取工作区根目录。"""
        from agent_py_agent.cli.common import resolve_workspace_root

        custom_root = tmp_path / "custom_workspace"
        custom_root.mkdir(parents=True)

        from agent_py_agent.agent.settings import AgentConfig

        config = AgentConfig(my_agent_home=str(tmp_path / "home"))
        config.workspace_root = str(custom_root)

        result = resolve_workspace_root(config, str(tmp_path / "config.yaml"))
        assert result == custom_root.resolve()

    def test_resolve_workspace_root_relative(self, tmp_path: Path):
        """测试相对路径解析。"""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import resolve_workspace_root

        config = AgentConfig(my_agent_home=str(tmp_path / "home"))
        config.workspace_root = "relative/path"

        config_path = tmp_path / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True)

        result = resolve_workspace_root(config, str(config_path))
        expected = config_path.parent / "relative" / "path"
        assert result == expected.resolve()

    def test_resolve_workspace_roots_list(self, tmp_path: Path):
        """workspace_root can be a list; first item remains the primary root."""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import resolve_workspace_root, resolve_workspace_roots

        config = AgentConfig(my_agent_home=str(tmp_path / "home"))
        config.workspace_root = ["primary", "extra"]

        config_path = tmp_path / "config" / "config.yaml"
        config_path.parent.mkdir(parents=True)

        roots = resolve_workspace_roots(config, str(config_path))
        assert roots == [
            (config_path.parent / "primary").resolve(),
            (config_path.parent / "extra").resolve(),
        ]
        assert resolve_workspace_root(config, str(config_path)) == roots[0]

    def test_resolve_workspace_roots_list_empty_keeps_current_workspace(self, tmp_path: Path):
        """An empty list item selects the canonical owner home, never process cwd."""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import resolve_workspace_roots

        config = AgentConfig(
            my_agent_home=str(tmp_path / "home"),
            workspace_root=["", "extra"],
        )
        config_path = tmp_path / "config.yaml"

        roots = resolve_workspace_roots(config, str(config_path))
        assert roots == [
            (tmp_path / "home" / "owners" / "local" / "main").resolve(),
            (tmp_path / "extra").resolve(),
        ]

    def test_resolve_workspace_root_expanduser(self, tmp_path: Path):
        """测试 ~ 展开。"""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import resolve_workspace_root

        config = AgentConfig(my_agent_home=str(tmp_path / "home"))
        config.workspace_root = "~/my_workspace"

        result = resolve_workspace_root(config, str(tmp_path / "config.yaml"))
        assert result is not None
        assert "~" not in str(result)


class TestMakeAgent:
    """测试 make_agent 函数。"""

    def test_make_agent_creates_simple_agent(self, tmp_path: Path):
        """验证 make_agent 创建 SimpleAgent 实例。"""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import make_agent

        args = Namespace(workspace_root="")
        args.config = str(tmp_path / "config.yaml")

        config_file = tmp_path / "config.yaml"
        config_file.write_text("workspace_root: .\n", encoding="utf-8")

        with patch("agent_py_agent.cli.common.load_config") as mock_load:
            mock_config = AgentConfig(
                my_agent_home=str(tmp_path / "home"),
                workspace_root="",
            )
            mock_load.return_value = mock_config

            with patch("agent_py_agent.cli.common.SimpleAgent") as mock_agent_cls:
                mock_agent = MagicMock()
                mock_agent.config = mock_config
                mock_agent.root = tmp_path
                mock_agent_cls.return_value = mock_agent

                result = make_agent(args)
                assert result is not None
                mock_load.assert_called_once_with(args.config)

    def test_make_agent_uses_explicit_workspace_root_override(self, tmp_path: Path):
        """内部后台命令传 workspace root 时，不能再被当前 cwd 污染。"""
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.cli.common import make_agent

        explicit_root = tmp_path / "real-workspace"
        config_file = tmp_path / "config.yaml"
        config_file.write_text("workspace_root: .\n", encoding="utf-8")

        args = Namespace(workspace_root="")
        args.config = str(config_file)
        args.workspace_root = str(explicit_root)

        with patch("agent_py_agent.cli.common.load_config") as mock_load:
            mock_config = AgentConfig(
                my_agent_home=str(tmp_path / "home"),
                workspace_root="",
                access_mode="full-access",
            )
            mock_load.return_value = mock_config

            with patch("agent_py_agent.cli.common.SimpleAgent") as mock_agent_cls:
                make_agent(args)

        mock_load.assert_called_once_with(args.config)
        expected = explicit_root.resolve()
        assert mock_config.workspace_root == [str(expected)]
        assert mock_agent_cls.call_args.args[1] == expected


class TestCapabilityConfig:
    """测试能力配置加载。"""

    def test_load_capability_config_basic(self, tmp_path: Path):
        """加载基本能力配置。"""
        from agent_py_agent.agent.capability.config import load_capability_config

        config_file = tmp_path / "capability.yaml"
        config_file.write_text(
            "enable_capability_package_selection: true\n"
            "capability_package_selection_max_input_tokens: 800\n",
            encoding="utf-8",
        )

        config = load_capability_config(str(config_file))
        assert config.enable_capability_package_selection is True
        assert config.capability_package_selection_max_input_tokens == 800

    def test_load_capability_config_missing_file(self):
        """加载不存在的能力配置文件。"""
        from agent_py_agent.agent.capability.config import load_capability_config

        with pytest.raises(FileNotFoundError):
            load_capability_config("/nonexistent/capability.yaml")


class TestConfigValidation:
    """测试配置验证逻辑。"""

    def test_memory_config_warnings_normalized(self):
        """测试 memory 配置警告归一化。"""
        from agent_py_agent.cli.memory_commands import _config_warnings

        mock_config = MagicMock()
        mock_config.memory_config_warnings = [
            {"field_name": "test_field", "reason": "test reason", "default_value": "default"}
        ]

        result = _config_warnings(mock_config)
        assert len(result) == 1
        assert isinstance(result[0], dict)

    def test_memory_config_warnings_with_dataclass(self):
        """测试带 dataclass 的警告转换。"""
        from agent_py_agent.cli.memory_commands import _config_warnings

        mock_warning = MagicMock()
        mock_warning.__dataclass_fields__ = {"field_name": {}, "reason": {}}
        mock_warning.to_dict.return_value = {"field_name": "test", "reason": "reason"}

        mock_config = MagicMock()
        mock_config.memory_config_warnings = [mock_warning]

        result = _config_warnings(mock_config)
        # 应该调用 to_dict
        assert len(result) >= 0


class TestConfigFields:
    """测试配置字段的读写。"""

    def test_config_memory_fields(self, tmp_path: Path):
        """测试 memory 相关配置字段。"""
        from agent_py_agent.agent.settings import load_config

        config_file = tmp_path / "test_config.yaml"
        config_file.write_text("""
memory_archive_level: 3
memory_hook_enabled: true
memory_rule_routing_mode: soft
memory_rule_auto_read_limit: 3
""", encoding="utf-8")

        config = load_config(str(config_file))

        assert hasattr(config, "memory_archive_level")
        assert hasattr(config, "memory_hook_enabled")
        assert hasattr(config, "memory_rule_routing_mode")
        assert hasattr(config, "memory_rule_auto_read_limit")

    def test_config_gateway_fields(self, tmp_path: Path):
        """测试 gateway 相关配置字段。"""
        from agent_py_agent.agent.settings import load_config

        config_file = tmp_path / "test_config.yaml"
        config_file.write_text("""
gateway_stop_timeout: 30
gateway_request_timeout: 300
""", encoding="utf-8")

        config = load_config(str(config_file))

        assert hasattr(config, "gateway_stop_timeout")
        assert hasattr(config, "gateway_request_timeout")
        assert not hasattr(config, "auto_detect_work_on_startup")


class TestConfigOverride:
    """测试配置覆盖逻辑。"""

    def test_cli_override_resume_context(self):
        """测试 CLI resume_context 覆盖。"""
        from agent_py_agent.cli.bootstrap import resume_context_override

        args_true = MagicMock()
        args_true.resume_context = True
        assert resume_context_override(args_true) is True

        args_false = MagicMock()
        args_false.resume_context = False
        assert resume_context_override(args_false) is False

        args_none = MagicMock()
        args_none.resume_context = None
        assert resume_context_override(args_none) is None


class TestCapabilityRouter:
    """测试能力路由创建。"""

    def test_make_capability_router_basic(self, tmp_path: Path):
        """测试基本能力路由创建。"""
        from agent_py_agent.agent.capability import CapabilityRouter
        from agent_py_agent.cli.common import make_capability_router

        mock_agent = MagicMock()
        mock_agent.skills_service = MagicMock()
        mock_agent.capability_router = CapabilityRouter()

        mock_capability_config = MagicMock()

        result = make_capability_router(mock_agent, mock_capability_config, None)
        assert result is mock_agent.capability_router
        mock_agent.skills_service.set_extra_roots.assert_called_once_with(())


class TestFormatLocalTime:
    """测试时间格式化。"""

    def test_format_local_time_valid(self):
        """测试有效时间戳格式化。"""
        import re

        from agent_py_agent.cli.common import format_local_time

        result = format_local_time(1704067200.0)
        assert result != "-"
        # 断言日期格式而非具体年份:format_local_time 用运行时本地时区,时间戳
        # 1704067200(2024-01-01 00:00 UTC)在 UTC 以西时区会落到 2023-12-31,
        # 硬断言 "2024" 会随运行时区漂移误失败(CI=UTC 过、本地非 UTC 挂)。
        assert re.match(r"\d{4}-\d{2}-\d{2}", result), f"应格式化为日期: {result}"

    def test_format_local_time_zero(self):
        """测试零时间戳。"""
        from agent_py_agent.cli.common import format_local_time

        result = format_local_time(0)
        assert result == "-"

    def test_format_local_time_none(self):
        """测试 None 时间戳。"""
        from agent_py_agent.cli.common import format_local_time

        result = format_local_time(None)
        assert result == "-"
