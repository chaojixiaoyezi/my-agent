"""受管目录换名时只认打开的原父目录。各写口、缺席恢复及交付不得经别名跨目录。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import store_tasks
from agent_py_agent.agent.memory_archive.tail_lines import read_last_nonblank_line
from agent_py_agent.agent.user_space import run_workspace
from agent_py_agent.tests.test_tool_turn_workspace import _promote, _question


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("walk", [False, True])
def test_reads_append_and_create_require_original_directory(tmp_path, kind, walk, monkeypatch):
    if walk:
        monkeypatch.delattr(os, "O_NOFOLLOW_ANY", raising=False)
    env = _question(tmp_path, kind)
    link = _promote(env)
    work = Path(link.task_path) / "work"
    timeline = work / "timeline.jsonl"
    timeline.write_text('{"record": 1}\n')
    identity = work / "run_workspace.json"
    before = identity.read_bytes()
    contents = {p.name: p.read_bytes() for p in work.iterdir()}
    moved = work.rename(work.with_name("original"))
    work.symlink_to(moved, target_is_directory=True)
    for operation in (
        lambda: run_workspace._activation_identity(identity),
        lambda: read_last_nonblank_line(timeline),
        lambda: json_io.append_private_jsonl_records_unlocked(timeline, [{"record": 2}]),
        lambda: json_io.append_private_jsonl_records_unlocked(work / "new.jsonl", [{"record": 3}]),
        lambda: json_io.write_private_text_file_atomic_unlocked(identity, "变化"),
        lambda: json_io.write_private_json_file_atomic_no_newline_unlocked(work / "stage/file", {}),
        lambda: run_workspace.append_run_event(timeline, {"record": 4}),
    ):
        with pytest.raises((OSError, ValueError)):
            operation()
    assert (moved / identity.name).read_bytes() == before
    assert (moved / timeline.name).read_text() == '{"record": 1}\n'
    assert {p.name: p.read_bytes() for p in moved.iterdir()} == contents
    source = env.store.storage.task_path(link.task_id)
    alias = source.parent.with_name("alias")
    alias.symlink_to(source.parent, target_is_directory=True)
    result, error = store_tasks._read_task_link(alias / source.name, link.task_id)
    assert result is None and error


@pytest.mark.parametrize("writer", ["text", "json", "bytes"])
@pytest.mark.parametrize("abort", [False, True])
def test_publish_and_abort_stay_on_same_directory(tmp_path, monkeypatch, writer, abort):
    parent, other = tmp_path / "original", tmp_path / "other"
    parent.mkdir()
    other.mkdir()
    dest = parent / "record"
    (other / dest.name).write_text("原件")
    before = json_io._replace_with_retry
    moves = []

    def publish(tmp, path, **options):
        moves.append(parent.rename(tmp_path / "moved"))
        parent.symlink_to(other, target_is_directory=True)
        (other / tmp.name).write_text("未交付")
        if abort:
            raise OSError("提交中断")
        return before(tmp, path, **options)

    monkeypatch.setattr(json_io, "_replace_with_retry", publish)
    calls = {
        "text": lambda: json_io.write_private_text_file_atomic_unlocked(dest, "提交"),
        "bytes": lambda: json_io.write_private_bytes_file_atomic_unlocked(dest, "提交".encode()),
        "json": lambda: json_io.write_private_json_file_atomic_no_newline_unlocked(dest, {"ok": True}, durable=True),
    }
    if abort:
        with pytest.raises(OSError, match="提交中断"):
            calls[writer]()
        assert not list(moves[0].iterdir())
    else:
        calls[writer]()
        result = (moves[0] / dest.name).read_text()
        assert (json.loads(result) == {"ok": True}) if writer == "json" else (result == "提交")
    assert sorted(f.read_text() for f in other.iterdir()) == ["原件", "未交付"]


@pytest.mark.parametrize("kind", ["main", "user"])
def test_retire_only_lock_inside_parent(tmp_path, monkeypatch, kind):
    env = _question(tmp_path, kind)
    root = Path(_promote(env).task_path)
    work = root / "work"
    other = root / "other"
    other.mkdir()
    path = work / "state.json"
    standby = other / "state.json.lock"
    standby.write_bytes(b"")
    original = json_io._descriptor_matches_lock_path

    with json_io.terminal_json_path(path, retire_empty_lock=True) as retire:
        def changed(fd, lock, **options):
            result = original(fd, lock, **options)
            work.rename(root / "saved")
            work.symlink_to(other, target_is_directory=True)
            return result

        monkeypatch.setattr(json_io, "_descriptor_matches_lock_path", changed)
        retire()
    assert standby.exists()
    assert not (root / "saved" / standby.name).exists()


@pytest.mark.parametrize("kind", ["main", "user"])
def test_recover_directories_and_packed_files_without_aliases(tmp_path, kind):
    from agent_py_agent.agent.user_space import run_dir_pack

    env = _question(tmp_path, kind)
    task = env.task
    link = _promote(env)
    root = Path(link.task_path)
    work = root / "work"
    moved = work.rename(root / "original")
    before = {p.name: p.read_bytes() for p in moved.iterdir()}
    work.symlink_to(moved, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        run_workspace.recover_first_directory(env.owner, task, link.created_at)
    with pytest.raises((OSError, ValueError)):
        run_dir_pack._write_tree(env.owner, root.relative_to(env.owner).parts,
                                 {"dirs": {"": "700", "work": "700"}},
                                 {"work/extra": (b"data", 1, 0o600)}, run_dir_pack._fill_member)
    assert {p.name: p.read_bytes() for p in moved.iterdir()} == before


@pytest.mark.parametrize("put", ["_write_member", "_fill_member"])
def test_long_names_and_disks_without_hard_links_come_back(tmp_path, monkeypatch, put):
    """单段名字能到 255 字节，暂存名不能再往上加；整棵恢复在独占的暂存树里写，不需要磁盘支持硬链接。"""
    from agent_py_agent.agent.user_space import run_dir_pack

    name = "长" * 80 + ".jsonl"
    if put == "_write_member":
        monkeypatch.setattr(run_dir_pack, "publish_exclusive",
                            lambda *_, **__: pytest.fail("独占的暂存树里不需要再改名发布"))
    root = tmp_path.resolve()
    unit = {"dirs": {"": "700", "work": "700", "work/logs": "700"}}
    members = {f"work/logs/{name}": (b"body\n", 1_700_000_000_000_000_000, 0o600), "work/state.json": (b"{}", 5, 0o640)}
    run_dir_pack._write_tree(root, ("kept",), unit, members, getattr(run_dir_pack, put))
    for rel, (raw, stamp, mode) in members.items():
        found = root / "kept" / rel
        assert (found.read_bytes(), found.stat().st_mtime_ns, found.stat().st_mode & 0o777) == (raw, stamp, mode)
    assert sorted(p.name for p in (root / "kept/work/logs").iterdir()) == [name]
