"""每个 AgentConfig 字段都必须有读取方：配置必须真的生效（参数中心，2026-09-27）。

背景：vision_* 六项、lsp_servers、scheduler_mode、extensions_dir、continuation_reminder_seconds、task_max_grandchildren
在功能移除或改造后仍留在配置里，my-agent 据此误判能力（例如“看图额度只有 1024”），用户改了也不生效。
判据只认结构化事实：字段名以属性访问或字符串键出现在 settings/config.py 之外的产品代码里，或者由决策设置映射
`decision_config_fields()` 按字段名读取；不按前后缀猜动态拼接。
"""
from __future__ import annotations

import re
from dataclasses import fields
from pathlib import Path

from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.decision_settings_defaults import decision_config_fields

_PACKAGE = Path(__file__).resolve().parents[1]
_DEFINITION = _PACKAGE / "agent" / "settings" / "config.py"


_REFERENCE = re.compile(r"\.([A-Za-z_]\w*)|[\"']([A-Za-z_]\w*)[\"']")


def _referenced_names() -> set[str]:
    names: set[str] = set()
    for path in _PACKAGE.rglob("*.py"):
        if "tests" in path.relative_to(_PACKAGE).parts or path == _DEFINITION:
            continue
        for attribute, key in _REFERENCE.findall(path.read_text(encoding="utf-8", errors="ignore")):
            names.add(attribute or key)
    return names


def test_every_config_field_has_a_reader():
    referenced = _referenced_names()
    mapped = {name for domain, name in decision_config_fields().values() if domain in {"agent", "memory"}}
    unread = [item.name for item in fields(AgentConfig) if item.name not in referenced | mapped]
    assert unread == [], f"这些配置项没有任何读取方，改了也不生效：删除它们，或让读取方真正使用它们：{unread}"


def test_retired_background_sample_size_is_ignored_without_rewriting_yaml(tmp_path):
    from agent_py_agent.agent.settings.config import load_config
    from agent_py_agent.agent.settings.parameter_registry import parameter_registry

    key = "background_report_settled_sample_entries"
    assert key not in parameter_registry()
    path = tmp_path / "agent_config.yaml"
    for value in ("256", "17", "obsolete-value"):
        original = f"{key}: {value}\nretention_scan_slice_entries: 73\n"
        path.write_text(original, encoding="utf-8")
        config = load_config(path)
        assert not hasattr(config, key) and key not in config.config_sources
        assert config.retention_scan_slice_entries == 73
        assert path.read_text(encoding="utf-8") == original
        warnings = [message for message in config.config_warnings if key in message]
        assert warnings == ([] if value == "256" else [f"{key}: 此配置已退役，非默认值未生效；原文件已保留。"])
