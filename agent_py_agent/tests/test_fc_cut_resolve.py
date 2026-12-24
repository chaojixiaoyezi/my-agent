"""普通项目提示文件：保留选源与读后去重，各自只观察一次。"""
from pathlib import Path

from agent_py_agent.agent.prompting_parts import builder
from agent_py_agent.agent.settings import AgentConfig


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
    assert events == ["resolve", "read", "resolve"]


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
