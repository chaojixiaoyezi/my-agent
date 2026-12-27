"""判过可以读的名字，在打开以前被换成指向别人文件的链接：读不出别人的内容；正常的别名、替换照常能读。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common import text_file_window
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool, filesystem_access_options

FOREIGN = "THE OTHER PERSON'S TEXT\n"
OWN = "MY OWN TEXT\n"


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    home = (tmp_path / "home").resolve()
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    mine, other = (home / "owners/providers/feishu/users" / name for name in ("ou_mine", "ou_other"))
    for owner, text in ((mine, OWN), (other, FOREIGN)):
        (owner / "workspace/notes").mkdir(parents=True)
        (owner / "workspace/notes/a.txt").write_text(text, encoding="utf-8")
    options = filesystem_access_options(path_access_mode="normal", owner_scope_root=str(mine))
    return mine / "workspace", other / "workspace", options


def _reader(mine: Path, options) -> ReadFileTool:
    return ReadFileTool(mine, 4000, [mine], options)


def _link_over(name: Path, target: Path) -> None:
    link = name.with_name(".link")
    link.symlink_to(target)
    os.replace(link, name)


def _folder_over(name: Path, target: Path) -> None:
    name.rename(name.with_name("notes.was"))
    name.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("swap", ["file", "folder"])
def test_a_name_swapped_after_the_decision_shows_nothing(world, monkeypatch, swap) -> None:
    mine, other, options = world
    name, real, swapped = mine / "notes/a.txt", text_file_window.text_file_fingerprint, []

    def at_the_first_look(path):
        if not swapped:
            swapped.append(path)
            if swap == "file":
                _link_over(name, other / "notes/a.txt")
            else:
                _folder_over(mine / "notes", other / "notes")
        return real(path)

    monkeypatch.setattr(text_file_window, "text_file_fingerprint", at_the_first_look)
    outcome = _reader(mine, options).execute({"path": "notes/a.txt"})
    assert swapped and not outcome.ok
    assert "OTHER PERSON" not in outcome.output


@pytest.mark.parametrize("way", ["open", "read_text", "read_bytes"])
def test_every_way_to_open_the_judged_place_is_checked(world, way) -> None:
    mine, other, options = world
    judged = _reader(mine, options).resolve_path("notes/a.txt")
    _link_over(mine / "notes/a.txt", other / "notes/a.txt")
    with pytest.raises(OSError, match="发生变化"):
        judged.open("rb") if way == "open" else getattr(judged, way)()


def test_honest_changes_and_aliases_stay_readable(world) -> None:
    mine, _other, options = world
    tool = _reader(mine, options)
    (mine / "alias.txt").symlink_to(mine / "notes/a.txt")
    assert "MY OWN TEXT" in tool.execute({"path": "alias.txt"}).output
    judged = tool.resolve_path("notes/a.txt")
    (mine / "notes/new.txt").write_text("NEW TEXT\n", encoding="utf-8")
    os.replace(mine / "notes/new.txt", mine / "notes/a.txt")  # 同一个名字换成自己的新内容
    assert judged.read_text(encoding="utf-8") == "NEW TEXT\n"
    _link_over(mine / "notes/a.txt", mine / "alias-target.txt")
    (mine / "alias-target.txt").write_text("STILL MINE\n", encoding="utf-8")
    assert judged.read_text(encoding="utf-8") == "STILL MINE\n"  # 换到了自己的另一处：同样允许读


def test_a_data_folder_reached_through_a_link_stays_readable(world, tmp_path, monkeypatch) -> None:
    mine, _other, _options = world
    alias, home = tmp_path / "linked-home", (tmp_path / "home").resolve()
    alias.symlink_to(home, target_is_directory=True)
    through = alias / mine.relative_to(home)
    monkeypatch.setenv("MY_AGENT_HOME", str(alias))
    linked = filesystem_access_options(path_access_mode="normal", owner_scope_root=str(through.parent))
    assert "MY OWN TEXT" in _reader(through, linked).execute({"path": "notes/a.txt"}).output


def test_a_system_that_cannot_name_the_open_file_still_refuses(world, monkeypatch) -> None:
    mine, other, options = world
    monkeypatch.setattr("agent_py_agent.agent.path_access_policy.directory_real_path", lambda descriptor: None)
    tool = _reader(mine, options)
    assert "MY OWN TEXT" in tool.execute({"path": "notes/a.txt"}).output
    judged = tool.resolve_path("notes/a.txt")
    _link_over(mine / "notes/a.txt", other / "notes/a.txt")
    with pytest.raises(OSError, match="发生变化"):
        judged.read_text(encoding="utf-8")
