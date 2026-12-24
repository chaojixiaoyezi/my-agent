"""项目提示来源与旧位置告警只复用各自的展示材料。"""
from collections import OrderedDict
from pathlib import Path

from agent_py_agent.agent.prompting_parts import builder
from agent_py_agent.agent.settings import AgentConfig, capability_config_reload


def test_project_default_label_uses_selection_observation(tmp_path, monkeypatch):
    name = "prompts/default.md"
    project_file = tmp_path / name
    project_file.parent.mkdir()
    project_file.write_text("project", encoding="utf-8")
    monkeypatch.setattr(builder, "_builtin_prompt_root", lambda: tmp_path / "package")
    reader = builder.PromptBuilder(AgentConfig(prompt_files=[name]), tmp_path)
    label = str(project_file.resolve())
    events = []
    resolve, read_bytes = Path.resolve, Path.read_bytes

    def observe_resolve(path, strict=False):
        if path == project_file:
            events.append("resolve")
        return resolve(path, strict=strict)

    def observe_read(path):
        if path == project_file:
            events.append("read")
        return read_bytes(path)

    monkeypatch.setattr(Path, "resolve", observe_resolve)
    monkeypatch.setattr(Path, "read_bytes", observe_read)
    assert reader.read_prompt_files() == [f"# Prompt File: {label}\nproject"]
    # 能一次问系统"这条路径是不是已经是真路径"的平台，标签不必再展开一遍
    assert events[:2] == ["resolve", "read"] and events[2:] in ([], ["resolve"])


def test_new_project_default_is_visible_on_next_read(tmp_path, monkeypatch):
    name = "prompts/default.md"
    package = tmp_path / "package"
    bundled = package / name
    bundled.parent.mkdir(parents=True)
    bundled.write_text("bundled", encoding="utf-8")
    monkeypatch.setattr(builder, "_builtin_prompt_root", lambda: package)
    monkeypatch.setattr(builder, "_BUILTIN_PROMPT_TEXT_CACHE", {})
    reader = builder.PromptBuilder(AgentConfig(prompt_files=[name]), tmp_path)
    assert reader.read_prompt_files() == [f"# Prompt File: builtin:{name}\nbundled"]

    project_file = tmp_path / name
    project_file.parent.mkdir()
    project_file.write_text("project", encoding="utf-8")
    assert reader.read_prompt_files() == [f"# Prompt File: {project_file.resolve()}\nproject"]


def _legacy_warning_files(tmp_path, monkeypatch):
    legacy = tmp_path / "agent_py_agent" / "config" / "capability_config.yaml"
    bundled = tmp_path / "bundled.yaml"
    legacy.parent.mkdir(parents=True)
    bundled.write_bytes(b"packaged")
    monkeypatch.setattr(capability_config_reload, "bundled_capability_config_path", lambda: bundled)
    monkeypatch.setattr(capability_config_reload, "_LEGACY_WARNING_CACHE", OrderedDict())
    return legacy


def test_old_location_warning_formats_with_one_root_conversion(tmp_path, monkeypatch):
    legacy = _legacy_warning_files(tmp_path, monkeypatch)
    legacy.write_bytes(b"project")
    conversions = []

    class ProjectRoot:
        def __fspath__(self):
            conversions.append(1)
            return str(tmp_path)

    expected = (f"旧位置 {legacy} 有一份 capability 配置文件（不是随包默认），已不再读取；"
                f"用户 capability 配置统一放在 {tmp_path / 'config' / 'capability_config.yaml'}。")
    assert capability_config_reload._legacy_location_warning(ProjectRoot()) == expected
    assert conversions == [1]


def test_old_location_warning_observes_new_project_copy(tmp_path, monkeypatch):
    legacy = _legacy_warning_files(tmp_path, monkeypatch)
    assert capability_config_reload._legacy_location_warning(tmp_path) is None
    legacy.write_bytes(b"new local copy")
    assert str(legacy) in capability_config_reload._legacy_location_warning(tmp_path)
