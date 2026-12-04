"""验证旧审批开关位置的提示、部署配置权威及原文件不被改写。"""

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.settings.capability_config import (
    InvalidCapabilityPolicySwitch,
    default_capability_config_path,
)
from agent_py_agent.agent.settings.capability_config_reload import (
    DEPLOYMENT_ACTION_POLICY_SWITCH_KEYS,
    deployment_approval_migration_diagnostics,
    deployment_capability_config,
)


def _write_config(root, content):
    path = default_capability_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize("key", sorted(DEPLOYMENT_ACTION_POLICY_SWITCH_KEYS))
def test_legacy_value_is_reported_without_changing_authority(tmp_path, key):
    workspace = tmp_path / "workspace"
    home = SimpleNamespace(root=tmp_path / "home")
    old = _write_config(workspace, f"{key}: true\n")
    current = default_capability_config_path(home.root)

    diagnostics = deployment_approval_migration_diagnostics(workspace_root=workspace, home_root=home.root)
    (diagnostic,) = diagnostics
    assert diagnostic.code == "APPROVAL_SWITCH_CONFIG_MOVED"
    assert diagnostic.source == str(old)
    assert str(current) in diagnostic.message
    assert f"{key}: true" in diagnostic.message
    assert not current.exists()
    assert getattr(deployment_capability_config(home), key) is False

    _write_config(home.root, f"{key}: false\n")
    assert getattr(deployment_capability_config(home), key) is False
    _write_config(home.root, f"{key}: true\n")
    assert getattr(deployment_capability_config(home), key) is True
    assert old.read_text(encoding="utf-8") == f"{key}: true\n"

    _write_config(home.root, f"{key}: tru\n")
    with pytest.raises(InvalidCapabilityPolicySwitch, match=key):
        deployment_capability_config(home)


def test_shared_file_alias_is_not_a_legacy_source(tmp_path):
    home = tmp_path / "home"
    current = _write_config(home, "command_approval_filter_enabled: true\n")
    workspace = tmp_path / "workspace"
    old = default_capability_config_path(workspace)
    old.parent.mkdir(parents=True)
    old.symlink_to(current)

    assert deployment_approval_migration_diagnostics(workspace_root=home, home_root=home) == ()
    assert deployment_approval_migration_diagnostics(workspace_root=workspace, home_root=home) == ()


def test_unrelated_keys_are_ignored_and_invalid_legacy_value_is_redacted(tmp_path):
    workspace, home = tmp_path / "workspace", tmp_path / "home"
    old = _write_config(workspace, "im_tool_approvals_enabled: true\n")
    assert deployment_approval_migration_diagnostics(workspace_root=workspace, home_root=home) == ()

    old.write_text("target_scope_policy_enabled: private-raw-value\n", encoding="utf-8")
    (diagnostic,) = deployment_approval_migration_diagnostics(workspace_root=workspace, home_root=home)
    assert diagnostic.code == "APPROVAL_SWITCH_LEGACY_INVALID"
    assert "target_scope_policy_enabled" in diagnostic.message
    assert "private-raw-value" not in diagnostic.message
    assert deployment_capability_config(SimpleNamespace(root=home)).target_scope_policy_enabled is False


def test_unparseable_legacy_source_gets_an_actionable_warning(tmp_path):
    workspace, home = tmp_path / "workspace", tmp_path / "home"
    old = _write_config(workspace, 'target_scope_policy_enabled: "private-raw-value\n')
    (diagnostic,) = deployment_approval_migration_diagnostics(workspace_root=workspace, home_root=home)
    assert diagnostic.code == "APPROVAL_SWITCH_LEGACY_PARSE_ERROR"
    assert "CONFIG_PARSE_SCALAR" in diagnostic.message
    assert "private-raw-value" not in diagnostic.message
    assert old.is_file()


def test_unhashable_legacy_mapping_key_does_not_prevent_startup(tmp_path):
    workspace, home = tmp_path / "workspace", tmp_path / "home"
    old_value = "target_scope_policy_enabled: {['legacy-private']: 0}\n"
    old = _write_config(workspace, old_value)
    current = _write_config(home, "target_scope_policy_enabled: true\n")

    (diagnostic,) = deployment_approval_migration_diagnostics(workspace_root=workspace, home_root=home)
    assert diagnostic.code == "APPROVAL_SWITCH_LEGACY_PARSE_ERROR"
    assert "TypeError" in diagnostic.message and str(current) in diagnostic.message
    assert "legacy-private" not in diagnostic.message
    assert deployment_capability_config(SimpleNamespace(root=home)).target_scope_policy_enabled is True
    assert old.read_text(encoding="utf-8") == old_value
