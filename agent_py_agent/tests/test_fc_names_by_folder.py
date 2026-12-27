"""一句话要问几十个固定的名字有没有：文件夹没变过就不再一个一个问；增、删、换、改成链接都看得见。"""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.common import settled_files, step_looks


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda mtime_ns: True)
    place = tmp_path.resolve() / "home"
    (place / "memory").mkdir(parents=True)
    (place / "quota.json").write_text("{}", encoding="utf-8")
    return place


@pytest.fixture
def looks(monkeypatch):
    seen: list[str] = []
    real = os.lstat

    def lstat(path, *, dir_fd=None):
        seen.append(os.fspath(path))
        return real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", lstat)
    return seen


def _kinds(folder: Path, *names: str) -> list[int | None]:
    with step_looks.one_step():
        return [step_looks.kind(folder / name) for name in names]


def test_the_folder_answers_for_all_its_names(folder, looks):
    names = "memory", "quota.json", ".agents", "runtime.db"
    want = [stat.S_IFDIR, stat.S_IFREG, None, None]
    assert _kinds(folder, *names) == want
    looks.clear()
    assert _kinds(folder, *names) == want
    assert looks == [str(folder)], "文件夹没变过，四个名字一眼就够"


@pytest.mark.parametrize("change, want", [
    (lambda place: (place / "new").write_text("x", encoding="utf-8"), stat.S_IFREG),
    (lambda place: (place / "new").mkdir(), stat.S_IFDIR),
    (lambda place: (place / "new").symlink_to(place / "memory"), stat.S_IFLNK),
])
def test_a_new_name_is_seen_at_the_next_step(folder, change, want):
    assert _kinds(folder, "new", "memory") == [None, stat.S_IFDIR]
    time.sleep(0.02)
    change(folder)
    assert _kinds(folder, "new", "memory") == [want, stat.S_IFDIR]


def test_a_removed_or_replaced_name_is_seen_at_the_next_step(folder):
    assert _kinds(folder, "quota.json", "memory") == [stat.S_IFREG, stat.S_IFDIR]
    time.sleep(0.02)
    (folder / "quota.json").unlink()
    (folder / "memory").rmdir()
    (folder / "memory").write_text("now a file", encoding="utf-8")
    assert _kinds(folder, "quota.json", "memory") == [None, stat.S_IFREG]


def test_a_folder_changed_a_moment_ago_is_not_believed(folder, looks, monkeypatch):
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda mtime_ns: False)
    assert _kinds(folder, "memory", ".agents") == [stat.S_IFDIR, None]
    looks.clear()
    assert _kinds(folder, "memory", ".agents") == [stat.S_IFDIR, None]
    assert looks == [str(folder), str(folder / "memory"), str(folder / ".agents")]


def test_names_below_nothing_a_file_or_a_link(folder, tmp_path):
    (folder / "link").symlink_to(folder / "memory")
    (folder / "memory/notes.md").write_text("x", encoding="utf-8")
    assert _kinds(folder, "gone/deep.json", "quota.json/deep", "link/notes.md", "link/none") == [
        None, None, stat.S_IFREG, None]
    assert step_looks.kind(folder / "memory/..") == stat.S_IFDIR and step_looks.kind("/") == stat.S_IFDIR


def test_one_name_per_question_does_not_pile_up(folder):
    for number in range(settled_files._KNOWN_KINDS_COUNT * 2 + 3):
        assert _kinds(folder, f"ask-{number}.json", "memory") == [None, stat.S_IFDIR]
    assert len(settled_files._SETTLED.get(f"{folder}\0kinds")[1]) <= settled_files._KNOWN_KINDS_COUNT


def test_what_this_step_wrote_itself_is_seen_after_forgetting(folder):
    with step_looks.one_step():
        assert step_looks.kind(folder / "made.json") is None
        time.sleep(0.02)
        (folder / "made.json").write_text("{}", encoding="utf-8")
        step_looks.forget_file(folder / "made.json")
        assert step_looks.kind(folder / "made.json") == stat.S_IFREG


def test_a_path_below_a_proven_folder_needs_no_opening(folder, monkeypatch):
    (folder / "memory/routing").mkdir()
    asked: list[Path] = []
    real = step_looks.is_real_path

    def check(path, *, strict=False):
        asked.append(path)
        return real(path, strict=strict)

    # 整条路的核验只对文件夹做：要问的那个名字自己从不打开，它可能是正在用的数据库。
    monkeypatch.setattr(step_looks, "is_real_path", check)
    monkeypatch.setattr(Path, "resolve", lambda *_a, **_k: pytest.fail("路上没有链接，不该逐级解析"))
    with step_looks.one_step():
        for name in ("memory/routing", "memory", "quota.json", "memory/routing/INDEX.md", "blobs/tool_outputs/index.jsonl"):
            assert step_looks.step_real_path(folder / name) == folder / name
        assert asked == [folder / "memory", folder / "blobs/tool_outputs"], "上面证明过了，下面看名字是什么就够"
        assert step_looks.step_real_path(folder / "memory", strict=True) == folder / "memory"
        assert step_looks.step_real_path(folder / "quota.json", strict=True) == folder / "quota.json"
        assert asked[2:] == [folder], "要求必须存在时，再证明一次它们的文件夹"


@pytest.mark.parametrize("suffix", ["", "notes.md"])
def test_first_path_resolves_a_link_at_or_above_the_target(folder, tmp_path, suffix):
    away = tmp_path.resolve() / "away"
    away.mkdir()
    (away / "notes.md").touch()
    link = folder / "memory/routing"
    link.symlink_to(away)
    with step_looks.one_step():
        assert step_looks.step_real_path(link / suffix) == away / suffix


def test_a_link_below_a_proven_folder_is_followed_as_before(folder, tmp_path):
    away = tmp_path.resolve() / "away"
    away.mkdir()
    (folder / "linked").symlink_to(away)
    with step_looks.one_step():
        assert step_looks.step_real_path(folder) == folder
        assert step_looks.step_real_path(folder / "linked") == away
        assert step_looks.step_real_path(folder / "linked/x.json") == away / "x.json"
        with pytest.raises(FileNotFoundError):
            step_looks.step_real_path(folder / "none.json", strict=True)


# 多半没有的固定文件名：没有的靠文件夹那一眼，有的每一步都看它自己，就地改的内容不会动文件夹。
def test_a_file_that_is_there_is_looked_at_itself(folder, looks):
    names = "quota.json", "retention.json", "runtime.db", "nowhere/below"

    def entries():
        with step_looks.one_step():
            return [step_looks.entry_if_there(folder / name) for name in names]

    before = entries()
    assert before[0] is not None and before[1:] == [None] * 3
    looks.clear()
    with open(folder / "quota.json", "a", encoding="utf-8") as stream:
        stream.write(" ")
    after = entries()
    assert after[0].st_size == before[0].st_size + 1 and after[1:] == [None] * 3
    assert looks == [str(folder), str(folder / "quota.json")]


def test_the_names_of_a_folder_are_listed_once(folder, monkeypatch):
    listed, scandir = [], os.scandir
    monkeypatch.setattr(os, "scandir", lambda path: listed.append(os.fspath(path)) or scandir(path))
    (folder / "memory" / "a").touch()

    def names(limit=None):
        with step_looks.one_step():
            return step_looks.names(folder / "memory", limit=limit), step_looks.names(folder / "nowhere")

    assert names() == names() == (("a",), ()) and len(listed) == 1
    time.sleep(0.02)
    (folder / "memory" / "b").touch()
    assert names() == (("a", "b"), ()) and names(limit=1) == (("a", "b"), ()) and len(listed) == 2
    (folder / "link").symlink_to(folder / "memory")
    with step_looks.one_step():
        assert step_looks.names(folder / "link") == ("a", "b")
        assert step_looks.names(folder / "quota.json") == ()
