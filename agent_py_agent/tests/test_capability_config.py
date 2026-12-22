# LLM: 能力参数沿真实加载器验证；已删除的授权过期旋钮不得在 schema 或构造入口复活。
# 模块用途: 验证能力配置默认值、类型、退役字段与模板。
"""能力参数的加载、默认值和权限回归。

给人看的解释：
测试能力配置模块：能力配置加载、默认值、权限控制。
"""
import tempfile
import time
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.config import (
    CapabilityConfig,
    load_capability_config,
)
from agent_py_agent.agent.settings.config import load_simple_yaml

SHIPPED_TEMPLATE = Path(__file__).parents[1] / "config" / "capability_config.yaml"


class TestCapabilityConfigDefaults:
    """测试 CapabilityConfig 默认值。"""

    def test_capability_config_default_enable(self):
        """验证包推荐默认开启、一次选包默认关闭。"""
        config = CapabilityConfig()
        assert config.enable_capability_package_recommendations is True
        assert config.enable_capability_package_selection is False

    def test_capability_config_default_timeouts(self):
        """验证子代理默认不设置系统级超时墙。"""
        config = CapabilityConfig()
        assert config.subagent_run_timeout == 0
        assert config.subagent_heartbeat_timeout == 0

    def test_capability_config_default_limits(self):
        """验证限制默认值。"""
        config = CapabilityConfig()
        assert config.capability_candidate_limit == 5
        assert config.subagent_no_progress_attempt_limit == 4
        assert config.subagent_stream_activity_projection_enabled is True
        assert config.subagent_stream_activity_interval_seconds == 15

    def test_capability_config_zero_means_unlimited(self):
        """验证 0 表示不限制。"""
        config = CapabilityConfig()
        assert config.capability_grant_max_skills == 0
        assert config.capability_grant_max_tools == 0


# LLM: 退役键只告警，现存键仍按严格类型与默认值读取。
# 类用途: 验证实际能力配置加载器。
class TestLoadCapabilityConfig:
    """测试 load_capability_config 配置加载。"""

    def test_load_capability_config_file_not_found(self):
        """验证文件不存在时抛出异常。"""
        with pytest.raises(FileNotFoundError) as exc_info:
            load_capability_config("/nonexistent/path/capability.yaml")
        assert "能力路由配置文件不存在" in str(exc_info.value)

    def test_load_capability_config_valid_values(self):
        """验证加载有效配置。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("enable_capability_package_selection: true\n")
            f.write("capability_package_selection_max_input_tokens: 800\n")
            f.flush()
            path = Path(f.name)

        try:
            config = load_capability_config(path)
            assert config.enable_capability_package_selection is True
            assert config.capability_package_selection_max_input_tokens == 800
        finally:
            path.unlink()

    def test_load_capability_config_partial_values(self):
        """验证部分配置加载。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("enable_capability_package_selection: true\n")
            f.flush()
            path = Path(f.name)

        try:
            config = load_capability_config(path)
            assert config.enable_capability_package_selection is True
            # 其他字段使用默认值
            assert config.capability_package_selection_max_input_tokens == 3000
        finally:
            path.unlink()

    def test_load_capability_config_unknown_fields_rejected(self):
        """验证未知字段会直接报错。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("enable_capability_package_selection: true\n")
            f.write("unknown_field: value\n")
            f.flush()
            path = Path(f.name)

        try:
            # 2026-09-27 起与主配置一致：未知键只告警并忽略，不再拒绝加载（参数减量约定）。
            config = load_capability_config(path)
            assert any("unknown_field" in w for w in config.config_warnings)
            assert config.enable_capability_package_selection is True
        finally:
            path.unlink()

    def test_load_capability_config_empty_file(self):
        """验证空文件使用所有默认值。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("")
            f.flush()
            path = Path(f.name)

        try:
            config = load_capability_config(path)
            # 所有字段应该使用默认值
            assert config.enable_capability_package_selection is False
            assert config.capability_package_selection_max_input_tokens == 3000
        finally:
            path.unlink()

    def test_load_capability_config_with_integers(self):
        """验证整数类型配置项。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("subagent_failure_split_max_depth: 6\n")
            f.write("subagent_heartbeat_timeout: 300\n")
            f.flush()
            path = Path(f.name)

        try:
            config = load_capability_config(path)
            assert config.subagent_failure_split_max_depth == 6
            assert config.subagent_heartbeat_timeout == 300
        finally:
            path.unlink()

    # LLM: false不能通过已退役键关闭任务授权回收，其他布尔开关依然正常读取。
    # 函数用途: 验证布尔加载与退役授权键告警。
    def test_load_capability_config_with_booleans(self):
        """验证布尔类型配置项。"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("enable_capability_package_selection: true\n")
            f.write("capability_grant_expires_after_task: false\n")
            f.write("subagent_stream_activity_projection_enabled: false\n")
            f.flush()
            path = Path(f.name)

        try:
            config = load_capability_config(path)
            assert config.enable_capability_package_selection is True
            assert not hasattr(config, "capability_grant_expires_after_task")
            assert any("capability_grant_expires_after_task" in warning for warning in config.config_warnings)
            assert config.subagent_stream_activity_projection_enabled is False
        finally:
            path.unlink()


# LLM: 只验证现存配置及已删除开关的构造拒绝；授权协议事实由真实 grant 服务负责。
# 类用途: 验证能力配置字段边界。
class TestCapabilityConfigValidation:
    """测试 CapabilityConfig 字段验证。"""

    def test_capability_config_token_limits(self):
        """验证 token 限制字段。"""
        config = CapabilityConfig()
        assert config.capability_package_selection_max_input_tokens == 3000
        assert config.capability_bundle_max_tokens == 3000

    def test_capability_config_timeout_hierarchy(self):
        """验证默认不靠超时层级限制子代理。"""
        config = CapabilityConfig()
        assert config.subagent_heartbeat_timeout == 0
        assert config.subagent_run_timeout == 0

    # LLM: 授权过期是协议事实，不再是可配置布尔；构造旧键必须失败而非悄悄接受。
    # 函数用途: 验证授权开关从配置 schema 物理删除。
    def test_capability_config_grant_expiration(self):
        config = CapabilityConfig()
        assert not hasattr(config, "capability_grant_expires_after_task")
        with pytest.raises(TypeError):
            CapabilityConfig(capability_grant_expires_after_task=False)


class TestCapabilityConfigEdgeCases:
    """测试 CapabilityConfig 边界情况。"""

    def test_capability_config_all_zero_limits(self):
        """验证全 0 限制值。"""
        config = CapabilityConfig(
            capability_grant_max_skills=0,
            capability_grant_max_tools=0,
            capability_candidate_limit=0,
            subagent_failure_split_max_depth=0,
        )
        # 全 0 表示不限制
        assert config.capability_grant_max_skills == 0
        assert config.capability_candidate_limit == 0

    def test_capability_config_custom_limits(self):
        """验证自定义限制值。"""
        config = CapabilityConfig(
            capability_candidate_limit=10,
            capability_bundle_max_tokens=5000,
            subagent_no_progress_attempt_limit=5,
        )
        assert config.capability_candidate_limit == 10
        assert config.capability_bundle_max_tokens == 5000
        assert config.subagent_no_progress_attempt_limit == 5


# 函数用途: 列出 CapabilityConfig 里真正的配置键；config_warnings 是加载诊断，不是配置项。
def _config_field_names() -> set[str]:
    return {item.name for item in fields(CapabilityConfig)} - {"config_warnings"}


class TestShippedCapabilityTemplate:
    """随包 capability_config.yaml 是默认模板。

    Gateway 找不到 owner 下的配置文件时按 dataclass 默认值运行，daemon/subagents 等 CLI 子命令默认直接读模板，
    两边必须一致，否则同一台机器上不同入口的行为会互相打架。
    """

    def test_every_template_key_is_a_field_with_the_dataclass_default(self):
        """模板里的每个键都要被 CapabilityConfig 认识、加载无告警，且值等于 dataclass 默认值。"""
        raw = load_simple_yaml(SHIPPED_TEMPLATE)
        loaded = load_capability_config(SHIPPED_TEMPLATE)
        defaults = CapabilityConfig()
        assert loaded.config_warnings == []
        assert set(raw) <= _config_field_names()
        mismatched = {key: (getattr(loaded, key), getattr(defaults, key))
                      for key in raw if getattr(loaded, key) != getattr(defaults, key)}
        assert mismatched == {}

    def test_every_config_field_is_in_the_template(self):
        """CapabilityConfig 的每个字段都必须写进模板（带中文注释），不能只藏在 dataclass 里；不用的字段直接删。"""
        assert _config_field_names() - set(load_simple_yaml(SHIPPED_TEMPLATE)) == set()


@pytest.mark.parametrize('enabled', [True, False])
def test_group_shared_credential_flag_is_strict_and_matches_shipped_default(tmp_path, enabled):
    assert CapabilityConfig().im_group_shared_credentials_enabled is True
    assert load_capability_config(SHIPPED_TEMPLATE).im_group_shared_credentials_enabled is True
    path = tmp_path / 'capability.yaml'
    path.write_text('im_group_shared_credentials_enabled: ' + str(enabled).lower() + '\n')
    assert load_capability_config(path).im_group_shared_credentials_enabled is enabled


@pytest.mark.parametrize('invalid', ['yes', '1', 'null', 'auto'])
def test_group_shared_credential_flag_does_not_coerce_invalid_values(tmp_path, invalid):
    path = tmp_path / 'capability.yaml'
    path.write_text('im_group_shared_credentials_enabled: ' + invalid + '\n')
    with pytest.raises(ValueError):
        load_capability_config(path)


def test_legacy_capability_exports_share_canonical_classes_loader_and_cache(tmp_path, monkeypatch):
    from agent_py_agent.agent import capability
    from agent_py_agent.agent.capability import config as legacy_config
    from agent_py_agent.agent.capability import runtime_config_models as legacy_models
    from agent_py_agent.agent.capability import runtime_config_reload as legacy_reload
    from agent_py_agent.agent.settings import (
        capability_config,
        capability_config_models,
        capability_config_reload,
    )

    assert capability.CapabilityConfig is legacy_config.CapabilityConfig is capability_config.CapabilityConfig
    assert legacy_config.load_capability_config is capability_config.load_capability_config
    assert legacy_config.load_capability_config_report is capability_config.load_capability_config_report
    assert legacy_reload.capability_config_for_agent is capability_config_reload.capability_config_for_agent
    assert legacy_models.CapabilityConfigSnapshot is capability_config_models.CapabilityConfigSnapshot
    assert legacy_models.CapabilityConfigReloadResult is capability_config_models.CapabilityConfigReloadResult
    assert legacy_reload.load_capability_config_snapshot is capability_config_reload.load_capability_config_snapshot

    path = tmp_path / "capability.yaml"
    path.write_text("subagent_run_timeout: 56\n", encoding="utf-8")
    # 检查稳定同代的共享缓存，时间片内的新文件另测，不强迫它缓存。
    from agent_py_agent.agent.common import cache_freshness
    monkeypatch.setattr(cache_freshness, 'time', SimpleNamespace(
        time=lambda: time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1))
    parses = []
    parser = capability_config.load_simple_yaml

    def parse_once(config_path, **options):
        parses.append(config_path)
        return parser(config_path, **options)

    monkeypatch.setattr(capability_config, "load_simple_yaml", parse_once)
    parsed = legacy_config.load_capability_config(path)
    snapshot = capability_config_reload.load_capability_config_snapshot(path)
    assert type(snapshot) is legacy_models.CapabilityConfigSnapshot
    assert snapshot.config == parsed and snapshot.config is not parsed
    assert snapshot.config.subagent_run_timeout == 56
    assert parses == [path]


def test_bundled_capability_config_resolves_to_the_shipped_yaml():
    from agent_py_agent.agent.capability import runtime_config_reload as legacy
    from agent_py_agent.agent.settings import capability_config

    shipped = SHIPPED_TEMPLATE.resolve()
    assert capability_config.bundled_capability_config_path() == legacy.bundled_capability_config_path() == shipped
    assert capability_config.load_capability_config() == legacy.load_capability_config(shipped)
