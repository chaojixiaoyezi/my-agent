# LLM: 规范化保持现有参数语义，已迁走模型字段只告警，不能造默认后端。
# 模块用途: 验证配置类型、范围与迁移告警。
from __future__ import annotations

"""配置解析验证测试。"""

from pathlib import Path

import pytest

from agent_py_agent.agent.settings import load_config
from agent_py_agent.agent.settings.config import AgentConfig, normalize_agent_config


def _write_config(tmp_path, lines: list[str]):
    config_path = tmp_path / "agent_config.yaml"
    config_path.write_text("\n".join(lines), encoding="utf-8")
    return config_path


def test_normalize_agent_config_valid():
    data = {
        "model_backend": "echo",
        "request_timeout": "30",
        "max_tokens": "1024",
        "temperature": "0.7",
    }
    normalized, warnings = normalize_agent_config(data)
    assert warnings == []
    assert normalized["model_backend"] == "echo"
    assert normalized["request_timeout"] == 30
    assert normalized["max_tokens"] == 1024
    assert normalized["temperature"] == "0.7"


def test_agent_config_default_max_tokens_matches_shipped_config():
    shipped = load_config(Path(__file__).parents[1] / "config" / "agent_config.yaml")
    assert AgentConfig().max_tokens == shipped.max_tokens
    assert (
        AgentConfig().anthropic_prompt_cache_enabled
        is shipped.anthropic_prompt_cache_enabled
        is True
    )


def test_card_and_prompt_defaults_match_shipped_config():
    config_path = Path(__file__).parents[1] / "config" / "agent_config.yaml"
    shipped = load_config(config_path)
    defaults = AgentConfig()
    assert defaults.system_prompt == shipped.system_prompt
    assert defaults.prompt_files == shipped.prompt_files == ["builtin:prompts/default.md"]
    assert defaults.feishu_session_lock_enabled is shipped.feishu_session_lock_enabled is True
    assert defaults.feishu_personal_idle_lock_seconds == shipped.feishu_personal_idle_lock_seconds == 10800
    assert defaults.feishu_connection_mode == shipped.feishu_connection_mode == "long_connection"
    assert defaults.gateway_per_user_owner_scoping is shipped.gateway_per_user_owner_scoping is True
    assert defaults.tool_catalog_deferred_categories == shipped.tool_catalog_deferred_categories == [
        "collaboration",
        "web",
        "vision",
        "meta",
        "mcp",
    ]
    assert config_path.read_text(encoding="utf-8").count("gateway_per_user_owner_scoping:") == 1


@pytest.mark.parametrize("key", ("enable_file_syntax_diagnostics", "enable_memory_search_tool",
                                 "tool_discovery_cache_pin_enabled"))
def test_shipped_tool_switch_defaults_match_the_schema(key):
    shipped = load_config(Path(__file__).parents[1] / "config" / "agent_config.yaml")
    assert getattr(AgentConfig(), key) is getattr(shipped, key) is True


@pytest.mark.parametrize(("raw", "expected", "warns"), [
    (None, True, False), ("true", True, False), ("false", False, False), ('"false"', False, False),
    ('"on"', True, False), ('"off"', False, False), ('"bad-value"', True, True),
])
def test_tool_switches_load_as_booleans(tmp_path, raw, expected, warns):
    keys = ("enable_file_syntax_diagnostics", "enable_memory_search_tool", "tool_discovery_cache_pin_enabled")
    config = load_config(_write_config(tmp_path, [f"{key}: {raw}" for key in keys] if raw is not None else []))
    for key in keys:
        assert getattr(config, key) is expected
        warnings = [item for item in config.config_warnings if item.startswith(f"{key}:")]
        assert bool(warnings) is warns
        if warns:
            assert "expected a clear boolean" in warnings[0] and "using default True" in warnings[0]


def test_default_persistence_distinguishes_independent_goals_from_delegated_work(tmp_path):
    from agent_py_agent.agent.settings.config import DEFAULT_DELEGATED_EXECUTION_PERSISTENCE

    prompt = AgentConfig().system_prompt
    assert "运行时存在 current_goal 时，本轮负责该目标的完整要求" in prompt
    assert "每个代理最多一个未结束 Goal" in prompt
    assert "主子代理目标各自独立" in prompt
    assert "本轮自己创建的普通子代理只是分工，仍需接收结果、整合验证和交付" in prompt
    assert "只要当前用户目标仍有你已知的未完成部分" not in prompt
    assert "主子代理可按复杂度自行选择用 task_progress 建清单或直接执行" in prompt
    assert "普通任务不自动建立 Goal" in prompt
    assert "直接父级给你的当前 goal 是本轮完整工作边界" in DEFAULT_DELEGATED_EXECUTION_PERSISTENCE
    custom = load_config(_write_config(tmp_path, ['system_prompt: "用户自行维护的提示"']))
    assert custom.system_prompt == "用户自行维护的提示"


def test_terminal_tool_fold_defaults_match_shipped_config() -> None:
    config_path = Path(__file__).parents[1] / "config" / "agent_config.yaml"
    shipped = load_config(config_path)
    defaults = AgentConfig()

    assert (
        defaults.conversation_terminal_tool_fold_enabled
        is shipped.conversation_terminal_tool_fold_enabled
        is True
    )
    assert (
        defaults.conversation_terminal_tool_hot_tail_seconds
        == shipped.conversation_terminal_tool_hot_tail_seconds
        == 300
    )


def test_terminal_tool_fold_config_is_normalized_and_bounded() -> None:
    normalized, warnings = normalize_agent_config(
        {
            "conversation_terminal_tool_fold_enabled": "false",
            "conversation_terminal_tool_hot_tail_seconds": "120",
        }
    )

    assert warnings == []
    assert normalized["conversation_terminal_tool_fold_enabled"] is False
    assert normalized["conversation_terminal_tool_hot_tail_seconds"] == 120

    fallback, warnings = normalize_agent_config(
        {
            "conversation_terminal_tool_hot_tail_seconds": "999999",
        }
    )

    assert any("conversation_terminal_tool_hot_tail_seconds" in item for item in warnings)
    assert (
        fallback["conversation_terminal_tool_hot_tail_seconds"]
        == AgentConfig().conversation_terminal_tool_hot_tail_seconds
    )


def test_normalize_agent_config_type_coercion():
    data = {
        "request_timeout": 45,
        "max_tokens": 2048,
        "temperature": 0.5,
    }
    normalized, warnings = normalize_agent_config(data)
    assert warnings == []
    assert normalized["request_timeout"] == 45
    assert normalized["max_tokens"] == 2048
    assert normalized["temperature"] == "0.5"


def test_normalize_agent_config_out_of_range():
    data = {
        "request_timeout": "0",
        "max_tokens": "-100",
    }
    normalized, warnings = normalize_agent_config(data)
    assert len(warnings) == 2
    assert any("request_timeout" in w for w in warnings)
    assert any("max_tokens" in w for w in warnings)
    # 应该回退到默认值
    defaults_normalized, _ = normalize_agent_config({})
    assert normalized["request_timeout"] == defaults_normalized["request_timeout"]
    assert normalized["max_tokens"] == defaults_normalized["max_tokens"]


# LLM: 旧模型字段与未知键均只告警，不能因解析成功就恢复隐式 echo。
# 函数用途: 验证文件加载的退役字段告警和未配置状态。
def test_normalize_agent_config_unknown_keys(tmp_path):
    config_path = _write_config(
        tmp_path,
        [
            "model_backend: echo",
            "future_feature_enabled: true",
            "nonexistent_setting: abc",
        ],
    )
    config = load_config(config_path)
    assert any("future_feature_enabled" in w for w in config.config_warnings)
    assert any("nonexistent_setting" in w for w in config.config_warnings)
    assert config.model_backend == ""
    assert any("model_backend" in w for w in config.config_warnings)


def test_normalize_agent_config_invalid_model_backend():
    data = {"model_backend": "openai"}
    normalized, warnings = normalize_agent_config(data)
    assert any("model_backend" in w for w in warnings)
    assert normalized["model_backend"] == ""


def test_normalize_agent_config_temperature_range():
    # 正常温度
    data = {"temperature": "1.5"}
    normalized, warnings = normalize_agent_config(data)
    assert warnings == []
    assert normalized["temperature"] == "1.5"

    # 超出范围
    data = {"temperature": "3.0"}
    normalized, warnings = normalize_agent_config(data)
    assert any("temperature" in w for w in warnings)


# LLM: 正常运行额度照常生效，模型连接及采样参数只在目录里持久化。
# 函数用途: 验证普通参数有效且迁出键有准确告警。
def test_load_config_validates_and_keeps_warnings(tmp_path):
    config_path = _write_config(
        tmp_path,
        [
            "model_backend: echo",
            "request_timeout: 30",
            "max_tokens: 1024",
            "temperature: 0.7",
        ],
    )
    config = load_config(config_path)
    assert config.model_backend == ""
    assert config.request_timeout == 30
    assert config.max_tokens == 1024
    assert len(config.config_warnings) == 2
    assert all(any(key in warning for warning in config.config_warnings) for key in ("model_backend", "temperature"))


def test_load_config_warns_on_bad_values(tmp_path):
    config_path = _write_config(
        tmp_path,
        [
            "model_backend: invalid_backend",
            "request_timeout: 0",
            "temperature: 5.0",
            "unknown_future_key: true",
        ],
    )
    config = load_config(config_path)
    assert config.model_backend == ""  # 无效协议不自动使用模型
    assert config.request_timeout == 240  # default
    assert len(config.config_warnings) >= 3  # backend + timeout + temperature + unknown key


def test_load_config_coerces_string_numbers(tmp_path):
    config_path = _write_config(
        tmp_path,
        [
            "request_timeout: 120",
            "max_tokens: 2048",
        ],
    )
    config = load_config(config_path)
    assert config.request_timeout == 120
    assert config.max_tokens == 2048


def test_load_config_keeps_runner_timeout_by_role(tmp_path):
    config_path = _write_config(
        tmp_path,
        [
            'runner_timeout_by_role: {"root": "off", "coordinator": "off", "worker": 8}',
        ],
    )

    config = load_config(config_path)

    assert config.runner_timeout_by_role == {"root": "off", "coordinator": "off", "worker": 8}


def test_daemon_defaults_are_true():
    """验证 daemon_mutate_state 和 daemon_start_runners 默认值为 True。"""
    defaults_normalized, _ = normalize_agent_config({})
    assert defaults_normalized.get("daemon_mutate_state") is True, "daemon_mutate_state 默认应为 True"
    assert defaults_normalized.get("daemon_start_runners") is True, "daemon_start_runners 默认应为 True"


def test_subagent_debug_trace_level_defaults_to_off():
    """验证子代理调试追踪默认关闭，避免普通运行写额外测试日志。"""
    defaults_normalized, warnings = normalize_agent_config({})
    assert warnings == []
    assert defaults_normalized["subagent_debug_trace_level"] == 0


def test_subagent_debug_trace_level_accepts_zero_to_five():
    """验证子代理调试追踪等级只接受 0-5，方便测试期开不同详细度。"""
    normalized, warnings = normalize_agent_config({"subagent_debug_trace_level": "5"})
    assert warnings == []
    assert normalized["subagent_debug_trace_level"] == 5

    normalized_default, warnings = normalize_agent_config({"subagent_debug_trace_level": "6"})
    defaults_normalized, _ = normalize_agent_config({})
    assert any("subagent_debug_trace_level" in warning for warning in warnings)
    assert normalized_default["subagent_debug_trace_level"] == defaults_normalized["subagent_debug_trace_level"]


def test_lease_config_defaults():
    """验证 lease 失效判定配置项的默认值和 coerce 规则。"""
    defaults_normalized, _ = normalize_agent_config({})
    assert defaults_normalized.get("lease_stale_without_heartbeat_seconds") == 300


def test_lease_config_coercion():
    """验证 lease 配置项能接受合法值并拒绝越界值。"""
    data = {
        "lease_stale_without_heartbeat_seconds": "600",
    }
    normalized, warnings = normalize_agent_config(data)
    assert warnings == []
    assert normalized["lease_stale_without_heartbeat_seconds"] == 600


def test_lease_config_out_of_range():
    """验证 lease 配置项对过小值会报警并回退到默认值。"""
    data = {
        "lease_stale_without_heartbeat_seconds": "10",
    }
    normalized, warnings = normalize_agent_config(data)
    assert len(warnings) == 1
    defaults_normalized, _ = normalize_agent_config({})
    assert normalized["lease_stale_without_heartbeat_seconds"] == defaults_normalized["lease_stale_without_heartbeat_seconds"]
