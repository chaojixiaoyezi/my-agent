"""别人的文件不能经提示文件、大输出正文、任务回收站和伪造的子代理状态被读到或写到（claims 2、3、4、7），正常用法不受影响。"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.child_result_index import (
    child_result_index_from_nodes,
)
from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact
from agent_py_agent.agent.common import json_io, nofollow_fs
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError, resolve_owner_path
from agent_py_agent.agent.memory_archive.agent_run_workspace import (
    ensure_agent_run_workspace,
    read_agent_run_bytes_nofollow,
)
from agent_py_agent.agent.memory_archive.compact_tool_output_refs import _stream_index_rows
from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
    ExternalizeToolOutputRequest,
    externalize_tool_output_record,
)
from agent_py_agent.agent.prompting_parts.builder import PromptBuilder
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import task_trash
from agent_py_agent.agent.subagents.task_trash import TaskTrashMoveRequest, move_to_task_trash
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.tooling._filesystem_read import FileSystemAccessOptions, ReadFileTool

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录句柄与符号链接")

SECRET = "bob-private-record\nsecond line\n"


# 类用途: 同一数据目录下的管理员、两个普通用户和一处外部项目。
@pytest.fixture
def people(tmp_path: Path) -> SimpleNamespace:
    root = tmp_path.resolve() / "home"
    users = root / "owners" / "providers" / "feishu" / "users"
    alice, bob, admin = users / "ou_alice", users / "ou_bob", root / "owners" / "local" / "main"
    project = tmp_path.resolve() / "project"
    for folder in (alice / "workspace", alice / "tasks" / "d" / "t", bob / "workspace", admin / "workspace", project):
        folder.mkdir(parents=True)
    (bob / "SOUL.md").write_text(SECRET, encoding="utf-8")
    return SimpleNamespace(root=root, alice=alice, bob=bob, admin=admin, project=project)


def _builder(people: SimpleNamespace, home: Path, provider: str, kind: str) -> PromptBuilder:
    paths = SimpleNamespace(root=people.root, owner_home_dir=home, owner_provider=provider, owner_kind=kind)
    return PromptBuilder(AgentConfig(prompt_files=["builtin:prompts/default.md"]), people.root, home_paths=paths)


# 点名的提示文件：别人的、经链接指向别人的都不读并说明原因；自己的、自己目录里的链接照常。
def test_claim2_prompt_files_of_a_person_stay_in_the_own_folder(people: SimpleNamespace) -> None:
    space = people.alice / "workspace"
    (space / "own.md").write_text("alice-own", encoding="utf-8")
    (space / "inside.md").symlink_to(space / "own.md")
    (space / "outside.md").symlink_to(people.bob / "SOUL.md")
    reader = _builder(people, people.alice, "feishu", "user")
    for name in (people.bob / "SOUL.md", space / "outside.md", people.project / "notes.md"):
        shown = "\n".join(reader.read_prompt_files([str(name)], include_config=False))
        assert "没有读取" in shown and "bob-private" not in shown
    assert "alice-own" in reader.read_prompt_files([str(space / "inside.md")], include_config=False)[0]
    assert len(reader.read_prompt_files(["builtin:prompts/default.md"])) == 1


def test_claim2_administrator_still_reads_any_prompt_file(people: SimpleNamespace) -> None:
    (people.project / "notes.md").write_text("project-notes", encoding="utf-8")
    (people.admin / "workspace" / "proj").symlink_to(people.project)
    reader = _builder(people, people.admin, "local", "main")
    for name in (people.project / "notes.md", people.admin / "workspace" / "proj" / "notes.md"):
        assert "project-notes" in reader.read_prompt_files([str(name)], include_config=False)[0]


def _big_output(root: Path, call_id: str) -> dict:
    return externalize_tool_output_record(ExternalizeToolOutputRequest(
        root=root, tool="probe", call_id=call_id, output="x" * 600_000, ok=True, min_chars=0))


# 大输出正文写到一半，存放的文件夹被换成指向别人的链接：正文仍落在原来的文件夹里。
def test_claim3_big_output_never_lands_in_another_folder(people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    folder, target = people.alice / "blobs" / "tool_outputs", people.bob / "workspace"
    _big_output(people.alice, "first")
    replace, saved = json_io.os.replace, people.alice / "blobs" / "saved"

    def swap_then_replace(source, destination, **folders):
        if not saved.exists():
            folder.rename(saved)
            folder.symlink_to(target)
        return replace(source, destination, **folders)

    monkeypatch.setattr(json_io.os, "replace", swap_then_replace)
    with pytest.raises(OSError):
        _big_output(people.alice, "second")
    assert list(target.iterdir()) == [] and len(list(saved.glob("*.blob"))) == 2


def test_claim3_index_behind_a_link_is_not_read(people: SimpleNamespace) -> None:
    rows = [{"conversation_request_id": "req-1", "preview": "bob-private"}]
    (people.bob / "index.jsonl").write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
    folder = people.alice / "blobs" / "tool_outputs"
    folder.mkdir(parents=True)
    (folder / "index.jsonl").symlink_to(people.bob / "index.jsonl")
    with pytest.raises(OSError):
        list(_stream_index_rows(people.alice, ("req-1", "req-2")))


# 回收站或授权的文件夹被换成指向别人的链接：什么都不移动，也不在那头留下清单。
@pytest.mark.parametrize("linked", ["trash", "scope", "task"])
def test_claim4_trash_refuses_links_to_another_person(people: SimpleNamespace, linked: str) -> None:
    task = people.alice / "tasks" / "d" / "t"
    if linked == "task":
        task.rmdir()
        task.symlink_to(people.bob)
        request = TaskTrashMoveRequest(task_dir=task, source_path="SOUL.md")
    elif linked == "trash":
        (task / "trash").symlink_to(people.bob / "workspace")
        (task / "draft.txt").write_text("draft", encoding="utf-8")
        request = TaskTrashMoveRequest(task_dir=task, source_path="draft.txt")
    else:
        (task / "out").symlink_to(people.bob)
        request = TaskTrashMoveRequest(task_dir=task, source_path="out/SOUL.md", allowed_roots=["out"])
    result = move_to_task_trash(request)
    assert not result.moved and result.blockers == ["path_leaves_owner_folder"] and result.reason
    assert (people.bob / "SOUL.md").read_text(encoding="utf-8") == SECRET and list((people.bob / "workspace").iterdir()) == []


# 判过之后、移动之前，命令把上级文件夹换成指向别人的链接。
@pytest.mark.parametrize("external", [False, True])
def test_claim4_folder_swapped_before_the_move(people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, external) -> None:
    task = people.alice / "tasks" / "d" / "t"
    folder = (people.project if external else task) / "out"
    folder.mkdir()
    (folder / "SOUL.md").write_text("mine", encoding="utf-8")
    choose = task_trash._unique_destination

    def swap(trash: Path, source: Path) -> Path:
        destination = choose(trash, source)
        folder.rename(folder.with_name("kept"))
        folder.symlink_to(people.bob)
        return destination

    monkeypatch.setattr(task_trash, "_unique_destination", swap)
    result = move_to_task_trash(TaskTrashMoveRequest(task_dir=task, source_path=folder / "SOUL.md", allowed_roots=[folder]))
    assert not result.moved
    assert (people.bob / "SOUL.md").read_text(encoding="utf-8") == SECRET


# 授权的外部目录照常回收；在另一块盘上时改名不成，复制后删除。
@pytest.mark.parametrize("other_disk", [False, True])
def test_claim4_granted_outside_folder_still_works(people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, other_disk) -> None:
    task, folder = people.alice / "tasks" / "d" / "t", people.project / "old"
    folder.mkdir()
    (folder / "a.txt").write_text("a", encoding="utf-8")
    if other_disk:
        monkeypatch.setattr(os, "rename", lambda *_, **__: (_ for _ in ()).throw(OSError(errno.EXDEV, "other disk")))
    result = move_to_task_trash(TaskTrashMoveRequest(task_dir=task, source_path=folder, allowed_roots=[people.project]))
    assert result.moved and not folder.exists() and (Path(result.destination) / "a.txt").read_text(encoding="utf-8") == "a"
    assert Path(result.manifest_ref).read_text(encoding="utf-8").count("\n") == 1


def _asked(people: SimpleNamespace, target: Path, tool=ReadFileTool) -> dict:
    options = FileSystemAccessOptions(owner_scope_root=str(people.alice))
    reader = tool(people.alice / "workspace", 2000, [people.alice / "workspace"], options)
    outcome = reader.execute({"path": str(target)})
    assert outcome.error_code == "WRONG_STATUS_SURFACE"
    return json.loads(outcome.output)


# 伪造的子代理状态列出别人的文件：不说它在不在、多大、几行；自己的产物（有第二个名字也算）照常列出。
@pytest.mark.parametrize("tool", [ReadFileTool, ListFilesTool])
def test_claim7_forged_state_tells_nothing_about_other_files(people: SimpleNamespace, tool) -> None:
    run = people.alice / "workspace" / "work" / "agents" / "subagent-x"
    run.mkdir(parents=True)
    own, second = people.alice / "workspace" / "own.md", people.alice / "workspace" / "second.md"
    own.write_text("a\nb\n", encoding="utf-8")
    os.link(own, second)
    (run / "alias.md").symlink_to(people.bob / "SOUL.md")
    refs = [str(own), str(people.bob / "SOUL.md"), str(run / "alias.md"), str(people.bob / "missing.md")]
    (run / "state.json").write_text(json.dumps({"status": "DONE", "artifact_refs": refs}), encoding="utf-8")
    row = _asked(people, run / "state.json", tool)["child_result_index_row"]
    assert row["read_order"] == [str(own)]
    assert row["primary_artifact_stats"] == [{"path": str(own), "size_bytes": 4, "line_count": 2, "char_count": 4}]


def test_claim7_state_file_linked_to_another_person_is_not_shown(people: SimpleNamespace) -> None:
    (people.bob / "state.json").write_text(json.dumps({"status": "DONE", "last_progress_summary": SECRET}), encoding="utf-8")
    run = people.alice / "workspace" / "work" / "agents" / "subagent-x"
    run.mkdir(parents=True)
    (run / "canonical_state.json").write_text("{}", encoding="utf-8")
    (run / "state.json").symlink_to(people.bob / "state.json")
    assert "child_result_index_row" not in _asked(people, run / "canonical_state.json")


# 管理员在自己工作区放一个指向外面项目的链接是正常用法；普通用户不行，谁的链接都不能指进别人的目录或程序的配置。
def test_only_the_administrator_may_link_to_a_project_elsewhere(people: SimpleNamespace) -> None:
    (people.project / "report.md").write_text("done", encoding="utf-8")
    (people.root / "config").mkdir()
    for home in (people.admin, people.alice):
        (home / "workspace" / "proj").symlink_to(people.project)
        (home / "workspace" / "config").symlink_to(people.root / "config")
        (home / "workspace" / "bob").symlink_to(people.bob)
        for name in ("config", "bob"):
            with pytest.raises(NoFollowPathError):
                resolve_owner_path(home / "workspace" / name)
    assert resolve_owner_path(people.admin / "workspace" / "proj" / "report.md") == people.project / "report.md"
    record = register_artifact(ArtifactRegistration(workspace_root=people.admin / "workspace", path="proj/report.md"))
    assert record.status == "ready" and record.path == str(people.project / "report.md")
    with pytest.raises(NoFollowPathError):
        resolve_owner_path(people.alice / "workspace" / "proj" / "report.md")


# 子代理交回的产物是用户文件，git、uv、cp -l 会给它第二个名字：照样列给父代理。
def test_child_output_with_a_second_name_is_listed(people: SimpleNamespace) -> None:
    report = people.alice / "workspace" / "report.md"
    report.write_text("done\n", encoding="utf-8")
    os.link(report, report.with_name("copy.md"))
    row = child_result_index_from_nodes(
        [{"run_id": "run-1", "status": "DONE", "expected_outputs": [str(report)]}], owner_home=people.alice)[0]
    assert row["primary_artifact_refs"] == [str(report)]
    assert row["primary_artifact_stats"] == [{"path": str(report), "size_bytes": 5, "line_count": 1, "char_count": 5}]


# Windows 没有目录句柄：子代理的运行目录照样要能建好、写入并读回，产物照样列出。
def test_child_run_folder_without_folder_handles(people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nofollow_fs, "_DIR_FD_SUPPORTED", False)
    task_dir = people.alice / "tasks" / "d" / "t"
    root = task_dir / "work" / "agents" / "run-1"
    task = SimpleNamespace(id="run-1", status="RUNNING", result="", task_workspace_dir=str(task_dir), findings=[])
    paths = ensure_agent_run_workspace(task=task, root=root, task_id="t", now=0.0)
    assert paths.final_report_md.is_file() and paths.state_json.is_file() and (root / "artifacts" / "reports").is_dir()
    assert read_agent_run_bytes_nofollow(paths.task_md, task_root=task_dir, homes=(str(people.alice),))
    row = child_result_index_from_nodes(
        [{"run_id": "run-1", "status": "DONE", "expected_outputs": [str(paths.task_md)]}], owner_home=people.alice)[0]
    assert row["primary_artifact_refs"] == [str(paths.task_md)]
