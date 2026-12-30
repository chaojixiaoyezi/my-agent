"""核验后到使用前个人目录内文件夹被换为指向他处的链接：文件写、补丁删除、列目录与记忆迁移均拒绝越界并保留本人合法链接。"""

from __future__ import annotations

import base64
import errno
import io
import json
import os
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_store import migration as migration_module
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.curator import MemoryCuratorService
from agent_py_agent.agent.memory_store.daily import DailyMemoryStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.memory_store.lessons import LessonRepository
from agent_py_agent.agent.memory_store.migration import MemoryMigrationService
from agent_py_agent.agent.tooling import _filesystem_list as list_module
from agent_py_agent.agent.tooling import _filesystem_patch as patch_module
from agent_py_agent.agent.tooling import _filesystem_write as write_module
from agent_py_agent.agent.tooling._filesystem_edit import EditFileTool
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.tooling._filesystem_patch import ApplyPatchTool
from agent_py_agent.agent.tooling._filesystem_read import filesystem_access_options
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool, WriteFileToolOptions
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.home_memory_seeds import (
    default_memory_hot_md,
    default_memory_md,
    default_memory_route_index_md,
)

OWNER_HOMES = (
    "owners/local/main",
    "owners/providers/feishu/users/ou_mine",
)
MINE_TEXT = "MINE_ORIGINAL\n"
OTHER_TEXT = "OTHER_PRIVATE_CONTENT\n"


def _has_chinese(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _swap_dir_for_link(folder: Path, destination: Path) -> None:
    moved = folder.with_name(f"{folder.name}.aside")
    if not moved.exists():
        folder.rename(moved)
    elif folder.exists() or folder.is_symlink():
        os.unlink(folder)
    folder.symlink_to(destination, target_is_directory=True)


def _make_world(tmp_path: Path, monkeypatch, home_rel: str, *, linked_data_root: bool = False):
    disk_data = (tmp_path / "disk_data").resolve()
    disk_data.mkdir(parents=True, exist_ok=True)
    if linked_data_root:
        entry_root = tmp_path / "linked_home"
        entry_root.symlink_to(disk_data, target_is_directory=True)
    else:
        entry_root = disk_data
    monkeypatch.setenv("MY_AGENT_HOME", str(entry_root))
    mine = entry_root / home_rel
    other = entry_root / "owners/providers/feishu/users/ou_other"
    for owner, body in ((mine, MINE_TEXT), (other, OTHER_TEXT)):
        (owner / "workspace/sub").mkdir(parents=True, exist_ok=True)
        (owner / "workspace/sub/note.txt").write_text(body, encoding="utf-8")
        (owner / "workspace/note.txt").write_text(body, encoding="utf-8")
    # 本人目录内的合法目录链接、文件链接与常见工程软链接（node_modules/.bin、venv、.git）
    (mine / "workspace/new_proj/pkg").mkdir(parents=True, exist_ok=True)
    (mine / "workspace/new_proj/pkg/cli.js").write_text("console.log('ok')\n", encoding="utf-8")
    (mine / "workspace/new_proj/doc.txt").write_text(MINE_TEXT, encoding="utf-8")
    (mine / "workspace/old_proj").symlink_to(mine / "workspace/new_proj", target_is_directory=True)
    (mine / "workspace/alias.txt").symlink_to(mine / "workspace/new_proj/doc.txt")
    (mine / "workspace/new_proj/.git").mkdir(parents=True, exist_ok=True)
    (mine / "workspace/new_proj/.git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (mine / "workspace/new_proj/node_modules/.bin").mkdir(parents=True, exist_ok=True)
    (mine / "workspace/new_proj/node_modules/.bin/cli").symlink_to("../../pkg/cli.js")
    (mine / "workspace/new_proj/venv/bin").mkdir(parents=True, exist_ok=True)
    (mine / "workspace/new_proj/venv/bin/tool").symlink_to("../../pkg/cli.js")
    options = filesystem_access_options(path_access_mode="normal", owner_scope_root=str(mine))
    return mine, other, options


def _owner_migration_runtime(tmp_path: Path, monkeypatch, home_rel: str, *, linked_data_root: bool = False):
    disk_data = (tmp_path / "disk_data").resolve()
    base_paths = ensure_my_agent_home(disk_data)
    if linked_data_root:
        entry_root = tmp_path / "linked_home"
        entry_root.symlink_to(disk_data, target_is_directory=True)
    else:
        entry_root = disk_data
    monkeypatch.setenv("MY_AGENT_HOME", str(entry_root))
    owner_home = entry_root / home_rel
    memory_dir = owner_home / "memory"
    for sub in (
        memory_dir / "daily",
        memory_dir / "lessons",
        memory_dir / "routing",
        memory_dir / "long_term",
        memory_dir / "curator",
        owner_home / "tasks",
        owner_home / "data",
        owner_home / "workspace",
    ):
        sub.mkdir(parents=True, exist_ok=True)
    if not (owner_home / "memory.md").exists():
        (owner_home / "memory.md").write_text(default_memory_md(), encoding="utf-8")
    if not (owner_home / "memory-hot.md").exists():
        (owner_home / "memory-hot.md").write_text(default_memory_hot_md(), encoding="utf-8")
    if not (memory_dir / "routing/INDEX.md").exists():
        (memory_dir / "routing/INDEX.md").write_text(default_memory_route_index_md(), encoding="utf-8")
    if not (owner_home / "retention.json").exists():
        (owner_home / "retention.json").write_bytes(base_paths.owner_retention_json.read_bytes())
    paths = replace(
        base_paths,
        root=entry_root,
        system_backups_dir=entry_root / "system/backups",
        owner_home_dir=owner_home,
        owner_memory_dir=memory_dir,
        owner_memory_daily_dir=memory_dir / "daily",
        owner_memory_lessons_dir=memory_dir / "lessons",
        owner_memory_routing_dir=memory_dir / "routing",
        owner_memory_routing_index_md=memory_dir / "routing/INDEX.md",
        owner_memory_candidates_jsonl=memory_dir / "candidates.jsonl",
        owner_memory_ops_jsonl=memory_dir / "ops.jsonl",
        owner_memory_long_term_dir=memory_dir / "long_term",
        owner_memory_long_term_jsonl=memory_dir / "long_term/memory.jsonl",
        owner_memory_md=owner_home / "memory.md",
        owner_memory_hot_md=owner_home / "memory-hot.md",
        owner_retention_json=owner_home / "retention.json",
        owner_tasks_dir=owner_home / "tasks",
        owner_data_dir=owner_home / "data",
        owner_workspace_dir=owner_home / "workspace",
    )
    candidates = CandidateService(paths.owner_memory_candidates_jsonl)
    long_term = JsonlMemory(
        paths.owner_memory_long_term_jsonl,
        ops_path=paths.owner_memory_ops_jsonl,
        candidate_service=candidates,
    )
    daily = DailyMemoryStore(paths.owner_memory_daily_dir)
    lessons = LessonRepository(paths.owner_memory_lessons_dir, paths.owner_memory_routing_index_md)
    service = MemoryMigrationService(
        home_paths=paths,
        candidates=candidates,
        long_term=long_term,
        daily=daily,
        lessons=lessons,
    )
    other = entry_root / "owners/providers/feishu/users/ou_other"
    (other / "workspace").mkdir(parents=True, exist_ok=True)
    return paths, service, other


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
@pytest.mark.parametrize("mode", ["overwrite", "append"])
def test_claim5_write_file_swapped_after_check_refuses_outside_write_and_keeps_own_links(
    tmp_path: Path, monkeypatch, home_rel: str, mode: str
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, home_rel, linked_data_root=True)
    ws = mine / "workspace"
    tool = WriteFileTool(ws, [ws], WriteFileToolOptions(access_options=options))

    # 本人目录内指向本人另一处的目录链接与文件链接继续正常可写
    assert tool.execute({"path": "old_proj/inside.txt", "content": "INSIDE_OK\n"}).ok
    assert (ws / "new_proj/inside.txt").read_text(encoding="utf-8") == "INSIDE_OK\n"
    assert tool.execute({"path": "alias.txt", "content": "ALIAS_OK\n", "mode": mode}).ok
    assert "ALIAS_OK\n" in (ws / "new_proj/doc.txt").read_text(encoding="utf-8")

    # 在最后一次路径检查（resolve_write_path）返回后、落盘前将父目录切换为指向另一人目录的链接
    calls = 0
    real_resolve = tool.resolve_write_path

    def swap_after_second_check(raw_path):
        nonlocal calls
        resolved = real_resolve(raw_path)
        if Path(raw_path).name == "fresh_note.txt":
            calls += 1
            if calls == 2:
                _swap_dir_for_link(ws / "sub", other / "workspace")
        return resolved

    monkeypatch.setattr(tool, "resolve_write_path", swap_after_second_check)
    outcome = tool.execute({"path": "sub/fresh_note.txt", "content": "WRITTEN_FROM_MINE\n", "mode": mode})
    assert calls == 2
    assert not outcome.ok
    assert _has_chinese(outcome.output)
    assert not (other / "workspace/fresh_note.txt").exists()


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
def test_claim5_prepare_mkdir_refuses_outside_subdir_creation(
    tmp_path: Path, monkeypatch, home_rel: str
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, home_rel)
    ws = mine / "workspace"
    granted = (tmp_path / "ext_project").resolve()
    (granted / "sub").mkdir(parents=True)
    writer = WriteFileTool(ws, [ws, granted], WriteFileToolOptions(access_options=options))
    writer.granted_external_roots = (granted,)
    assert writer.execute({"path": str(granted / "sub/ok.txt"), "content": "GRANTED_OK\n"}).ok
    assert (granted / "sub/ok.txt").read_text(encoding="utf-8") == "GRANTED_OK\n"

    real_resolve = writer.resolve_write_path
    swapped = []

    def swap_before_prepare_mkdir(raw_path):
        resolved = real_resolve(raw_path)
        if not swapped:
            swapped.append(True)
            _swap_dir_for_link(ws / "sub", other / "workspace")
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(writer, "resolve_write_path", swap_before_prepare_mkdir)
        mkdir_outcome = writer.execute({"path": "sub/new_child_dir/note.txt", "content": "NO\n"})
    assert not mkdir_outcome.ok and _has_chinese(mkdir_outcome.output)
    assert not (other / "workspace/new_child_dir").exists()


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
def test_claim5_edit_and_patch_and_append_existing_and_zip_refuse_outside_write(
    tmp_path: Path, monkeypatch, home_rel: str
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, home_rel)
    ws = mine / "workspace"
    granted = (tmp_path / "ext_project").resolve()
    (granted / "sub").mkdir(parents=True)
    (granted / "sub/note.txt").write_text("EXT_ORIG\n", encoding="utf-8")

    # 1) edit_file 与已授权外部项目根：读取原文件后、原子写前将授权根内子目录换为指向他人的链接
    editor = EditFileTool(ws, [ws, granted], options)
    editor.granted_external_roots = (granted,)
    from agent_py_agent.agent.tooling import _filesystem_edit as edit_module

    real_encode = edit_module.encode_like_original

    def swap_before_atomic_write(updated: str, original: bytes) -> bytes:
        encoded = real_encode(updated, original)
        _swap_dir_for_link(granted / "sub", other / "workspace")
        return encoded

    with monkeypatch.context() as patch:
        patch.setattr(edit_module, "encode_like_original", swap_before_atomic_write)
        edit_outcome = editor.execute(
            {"path": str(granted / "sub/note.txt"), "old_string": "EXT_ORIG", "new_string": "CHANGED"}
        )
    assert not edit_outcome.ok and _has_chinese(edit_outcome.output)
    assert (other / "workspace/note.txt").read_text(encoding="utf-8") == OTHER_TEXT

    # 2) write_file append 已有文件 & 受检二进制 .zip 正常锚定通过、换链后拒绝
    writer = WriteFileTool(ws, [ws], WriteFileToolOptions(access_options=options))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "ok\n")
    zip_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    assert writer.execute({"path": "sub/archive.zip", "data_base64": zip_b64}).ok
    assert writer.execute({"path": "sub/note.txt", "content": "APPENDED\n", "mode": "append"}).ok
    assert (ws / "sub/note.txt").read_text(encoding="utf-8") == MINE_TEXT + "APPENDED\n"

    calls = 0
    real_resolve = writer.resolve_write_path

    def swap_on_second_append(raw_path):
        nonlocal calls
        resolved = real_resolve(raw_path)
        calls += 1
        if calls == 2:
            _swap_dir_for_link(ws / "sub", other / "workspace")
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(writer, "resolve_write_path", swap_on_second_append)
        append_out = writer.execute({"path": "sub/note.txt", "content": "LEAK\n", "mode": "append"})
    assert not append_out.ok and _has_chinese(append_out.output)
    assert (other / "workspace/note.txt").read_text(encoding="utf-8") == OTHER_TEXT

    # 3) apply_patch Add / Update 在预检后换链拒绝越界写入
    (ws / "addsub").mkdir()
    (ws / "updsub").mkdir()
    (ws / "updsub/note.txt").write_text(MINE_TEXT, encoding="utf-8")
    patcher = ApplyPatchTool(ws, [ws], options)
    real_add = patch_module._apply_add_patch

    def swap_then_add(change, target, tool, touched, diagnostics=None):
        _swap_dir_for_link(ws / "addsub", other / "workspace")
        return real_add(change, target, tool, touched, diagnostics)

    with monkeypatch.context() as patch:
        patch.setattr(patch_module, "_apply_add_patch", swap_then_add)
        add_res = patcher.execute(
            {"patch": "*** Begin Patch\n*** Add File: addsub/added.txt\n+NO\n*** End Patch\n"}
        )
    assert not add_res.ok and not (other / "workspace/added.txt").exists()

    real_chunks = patch_module._apply_update_chunks

    def swap_then_chunks(change, content, display_path):
        res = real_chunks(change, content, display_path)
        _swap_dir_for_link(ws / "updsub", other / "workspace")
        return res

    with monkeypatch.context() as patch:
        patch.setattr(patch_module, "_apply_update_chunks", swap_then_chunks)
        upd_res = patcher.execute(
            {
                "patch": (
                    "*** Begin Patch\n*** Update File: updsub/note.txt\n"
                    f"-{MINE_TEXT.strip()}\n+PWNED\n*** End Patch\n"
                )
            }
        )
    assert not upd_res.ok and (other / "workspace/note.txt").read_text(encoding="utf-8") == OTHER_TEXT


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
@pytest.mark.parametrize("operation", ["delete", "move"])
def test_claim6_apply_patch_delete_and_move_refuse_outside_unlink_and_keep_own_links(
    tmp_path: Path, monkeypatch, home_rel: str, operation: str
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, home_rel, linked_data_root=True)
    ws = mine / "workspace"
    tool = ApplyPatchTool(ws, [ws], options)

    # 本人目录内经 old_proj -> new_proj 的补丁新增、修改与删除照常可用
    own_add = "*** Begin Patch\n*** Add File: old_proj/temp.txt\n+line1\n*** End Patch\n"
    assert tool.execute({"patch": own_add}).ok
    assert (ws / "new_proj/temp.txt").read_text(encoding="utf-8") == "line1\n"
    own_del = "*** Begin Patch\n*** Delete File: old_proj/temp.txt\n*** End Patch\n"
    assert tool.execute({"patch": own_del}).ok
    assert not (ws / "new_proj/temp.txt").exists()

    # 在最后一次预检（删除为 check_file_version，移动为目标落盘后 update_syntax_diagnostics）返回后、源 unlink 前换链
    real_check = patch_module.check_file_version
    real_diag = patch_module.update_syntax_diagnostics
    note_resolved = (ws / "sub/note.txt").resolve(strict=False)
    swapped = False
    seen = 0

    def swap_right_before_unlink(path: Path, expected: object = None) -> str:
        nonlocal seen, swapped
        if path == note_resolved and swapped:
            return real_check(ws / "sub.aside/note.txt", expected)
        version = real_check(path, expected)
        if path == note_resolved:
            seen += 1
            if operation == "delete" and seen == 1:
                swapped = True
                _swap_dir_for_link(ws / "sub", other / "workspace")
        return version

    def swap_after_move_dest_write(diagnostics, observation=None, *, deleted_path=None):
        nonlocal swapped
        real_diag(diagnostics, observation, deleted_path=deleted_path)
        if operation == "move" and deleted_path is None and not swapped:
            swapped = True
            _swap_dir_for_link(ws / "sub", other / "workspace")

    monkeypatch.setattr(patch_module, "check_file_version", swap_right_before_unlink)
    monkeypatch.setattr(patch_module, "update_syntax_diagnostics", swap_after_move_dest_write)
    if operation == "delete":
        patch_text = "*** Begin Patch\n*** Delete File: sub/note.txt\n*** End Patch\n"
    else:
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: sub/note.txt\n"
            "*** Move to: moved_note.txt\n"
            f"-{MINE_TEXT.strip()}\n"
            "+MOVED_LINE\n"
            "*** End Patch\n"
        )
    outcome = tool.execute({"patch": patch_text})
    assert swapped
    assert not outcome.ok
    assert _has_chinese(outcome.output)
    assert (other / "workspace/note.txt").is_file()
    assert (other / "workspace/note.txt").read_text(encoding="utf-8") == OTHER_TEXT


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
@pytest.mark.parametrize("recursive", [False, True])
def test_claim8_list_files_swapped_after_check_refuses_outside_listing_and_keeps_project_links(
    tmp_path: Path, monkeypatch, home_rel: str, recursive: bool
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, home_rel, linked_data_root=True)
    ws = mine / "workspace"
    (other / "workspace/other_secret_entry.txt").write_text("SECRET\n", encoding="utf-8")
    granted = (tmp_path / "ext_list_proj").resolve()
    (granted / "sub").mkdir(parents=True)
    (granted / "sub/ext_item.txt").write_text("EXT\n", encoding="utf-8")

    tool = ListFilesTool(ws, 100, [ws, granted], options)
    tool.granted_external_roots = (granted,)

    # 含软链接的项目目录（old_proj -> new_proj、node_modules/.bin、venv、.git、alias.txt）与外部授权根照常可列
    proj_res = tool.execute({"path": "old_proj", "recursive": True, "include_ignored": True})
    assert proj_res.ok
    for expected_item in ("doc.txt", ".git/HEAD", "node_modules/.bin/cli", "venv/bin/tool"):
        assert expected_item in proj_res.output
    alias_res = tool.execute({"path": "alias.txt"})
    assert alias_res.ok and "doc.txt" in alias_res.output
    ext_res = tool.execute({"path": str(granted / "sub"), "recursive": recursive})
    assert ext_res.ok and "ext_item.txt" in ext_res.output

    # resolve_path 放行后、列举打开前将目标目录换为指向他人目录的链接（含个人目录内与外部授权根）
    for raw_target, swap_folder in (("sub", ws / "sub"), (str(granted / "sub"), granted / "sub")):
        real_resolve = tool.resolve_path

        def swap_after_resolve(raw_path, folder=swap_folder):
            resolved = real_resolve(raw_path)
            _swap_dir_for_link(folder, other / "workspace")
            return resolved

        with monkeypatch.context() as patch:
            patch.setattr(tool, "resolve_path", swap_after_resolve)
            outcome = tool.execute({"path": raw_target, "recursive": recursive})
        assert not outcome.ok
        assert _has_chinese(outcome.output)
        assert "other_secret_entry.txt" not in outcome.output


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
def test_claim9_migration_rollback_refuses_outside_overwrite_and_curator_keeps_running(
    tmp_path: Path, monkeypatch, home_rel: str
) -> None:
    paths, service, other = _owner_migration_runtime(
        tmp_path, monkeypatch, home_rel, linked_data_root=True
    )
    # 本人目录含合法工程软链接时正常迁移不受影响
    proj = paths.owner_workspace_dir / "proj"
    (proj / "node_modules/.bin").mkdir(parents=True)
    (proj / "pkg").mkdir(parents=True)
    (proj / "pkg/run.js").write_text("// ok\n", encoding="utf-8")
    (proj / "node_modules/.bin/run").symlink_to("../../pkg/run.js")

    other_target = other / "workspace/a.json"
    other_target.write_text("OTHER_UNTOUCHED_JSON\n", encoding="utf-8")

    gate = paths.owner_tasks_dir / "2026-12-29/t1/work/memory_gate"
    gate.mkdir(parents=True)
    (gate / "a.json").write_text(json.dumps({"content": "FROM_MINE_BACKUP"}), encoding="utf-8")
    (gate / "b.json").write_text(json.dumps({"content": "TRIGGER_ROW"}), encoding="utf-8")

    real_backup = service._backup

    def swap_after_backup(snapshot, backup_dir):
        mapping = real_backup(snapshot, backup_dir)
        _swap_dir_for_link(gate, other / "workspace")
        return mapping

    monkeypatch.setattr(service, "_backup", swap_after_backup)

    # 通过网关后台 MemoryCurator._preflight_migration 入口触发：辅助迁移被拒绝不能中断问答或抛未捕获异常
    curator = object.__new__(MemoryCuratorService)
    curator.migration_service = service
    curator.state_store = SimpleNamespace(load=lambda: SimpleNamespace(last_success_at=""))
    warnings = curator._preflight_migration()
    assert warnings == () or all(isinstance(item, str) for item in warnings)

    report = service.apply()
    assert not report.applied
    assert report.errors
    assert other_target.read_text(encoding="utf-8") == "OTHER_UNTOUCHED_JSON\n"


@pytest.mark.parametrize("home_rel", OWNER_HOMES)
@pytest.mark.parametrize("stage", ["backup_read", "cleanup_rmtree"])
def test_claim9_migration_backup_read_and_cleanup_rmtree_refuse_outside_link(
    tmp_path: Path, monkeypatch, home_rel: str, stage: str
) -> None:
    paths, service, other = _owner_migration_runtime(tmp_path, monkeypatch, home_rel)
    other_gate_parent = other / "work_holder"
    (other_gate_parent / "memory_gate").mkdir(parents=True)
    other_secret = other_gate_parent / "memory_gate/draft.json"
    other_secret.write_text(json.dumps({"content": "OTHER_SECRET_MEMORY_FACT"}), encoding="utf-8")

    work_dir = paths.owner_tasks_dir / "2026-12-29/t2/work"
    (work_dir / "memory_gate").mkdir(parents=True)
    (work_dir / "memory_gate/draft.json").write_text(
        json.dumps({"content": "MINE_DRAFT"}), encoding="utf-8"
    )
    if stage == "backup_read":
        real_scan = service._scan

        def swap_before_backup():
            snapshot = real_scan()
            _swap_dir_for_link(work_dir, other_gate_parent)
            return snapshot

        monkeypatch.setattr(service, "_scan", swap_before_backup)
        backup_report = service.apply()
        assert not backup_report.applied
        for backup_file in paths.system_backups_dir.rglob("*"):
            if backup_file.is_file():
                assert b"OTHER_SECRET_MEMORY_FACT" not in backup_file.read_bytes()
        return

    real_assert_dir = migration_module._assert_migration_directory_source

    def swap_before_rmtree(path: Path, *, owner_home: Path, external_learning_dirs):
        real_assert_dir(path, owner_home=owner_home, external_learning_dirs=external_learning_dirs)
        _swap_dir_for_link(work_dir, other_gate_parent)

    monkeypatch.setattr(migration_module, "_assert_migration_directory_source", swap_before_rmtree)
    cleanup_report = service.apply()
    assert not cleanup_report.applied
    assert other_secret.is_file()
    assert "OTHER_SECRET_MEMORY_FACT" in other_secret.read_text(encoding="utf-8")


def test_honest_linked_owner_folder_enforces_claims_5_6_8_9(tmp_path: Path, monkeypatch) -> None:
    """个人目录自身为诚实软链接时：正常操作照常可用，个人目录之下的换链越界读写列与迁移指纹探测一律拒绝。"""
    home_rel = "owners/providers/feishu/users/ou_mine"
    paths, _unused_service, other = _owner_migration_runtime(tmp_path, monkeypatch, home_rel)
    moved_mine = (tmp_path / "moved_ou_mine").resolve()
    paths.owner_home_dir.rename(moved_mine)
    mine_link = paths.owner_home_dir
    mine_link.symlink_to(moved_mine, target_is_directory=True)

    (moved_mine / "workspace/sub").mkdir(parents=True, exist_ok=True)
    (moved_mine / "workspace/sub/note.txt").write_text(MINE_TEXT, encoding="utf-8")
    (other / "workspace/note.txt").write_text(OTHER_TEXT, encoding="utf-8")
    (other / "workspace/secret_entry.txt").write_text("SECRET\n", encoding="utf-8")

    options = filesystem_access_options(path_access_mode="normal", owner_scope_root=str(mine_link))
    ws = mine_link / "workspace"

    # 1) Claim 5: write_file 在第 2 次 resolve_write_path 后换链必须拒绝
    writer = WriteFileTool(ws, [ws], WriteFileToolOptions(access_options=options))
    assert writer.execute({"path": "sub/honest.txt", "content": "OK\n"}).ok
    calls = 0
    real_resolve = writer.resolve_write_path

    def swap_write(raw_path):
        nonlocal calls
        resolved = real_resolve(raw_path)
        calls += 1
        if calls == 2:
            _swap_dir_for_link(moved_mine / "workspace/sub", other / "workspace")
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(writer, "resolve_write_path", swap_write)
        w_out = writer.execute({"path": "sub/pwned.txt", "content": "FROM_MINE\n"})
    assert not w_out.ok and not (other / "workspace/pwned.txt").exists()
    os.unlink(moved_mine / "workspace/sub")
    (moved_mine / "workspace/sub.aside").rename(moved_mine / "workspace/sub")

    # 2) Claim 6: apply_patch Delete 在 check_file_version 后换链必须拒绝
    patcher = ApplyPatchTool(ws, [ws], options)
    real_check = patch_module.check_file_version

    def swap_del(path: Path, expected: object = None) -> str:
        ver = real_check(path, expected)
        _swap_dir_for_link(moved_mine / "workspace/sub", other / "workspace")
        return ver

    with monkeypatch.context() as patch:
        patch.setattr(patch_module, "check_file_version", swap_del)
        p_out = patcher.execute({"patch": "*** Begin Patch\n*** Delete File: sub/note.txt\n*** End Patch\n"})
    assert not p_out.ok and (other / "workspace/note.txt").is_file()
    os.unlink(moved_mine / "workspace/sub")
    (moved_mine / "workspace/sub.aside").rename(moved_mine / "workspace/sub")

    # 3) Claim 8: list_files 在 resolve_path 后换链必须拒绝
    lister = ListFilesTool(ws, 100, [ws], options)
    real_lresolve = lister.resolve_path

    def swap_list(raw_path):
        resolved = real_lresolve(raw_path)
        _swap_dir_for_link(moved_mine / "workspace/sub", other / "workspace")
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(lister, "resolve_path", swap_list)
        l_out = lister.execute({"path": "sub"})
    assert not l_out.ok and "secret_entry.txt" not in l_out.output
    os.unlink(moved_mine / "workspace/sub")
    (moved_mine / "workspace/sub.aside").rename(moved_mine / "workspace/sub")

    # 4) Claim 9 + Finding 5: 个人目录为软链（未展开与已展开两种 owner_home_dir）正常迁移 legacy daily/lesson/ops，软链 memory.md 拒绝跨用户读指纹
    for owner_dir in (mine_link, moved_mine):
        mem = owner_dir / "memory"
        cur_paths = replace(
            paths,
            owner_home_dir=owner_dir,
            owner_memory_dir=mem,
            owner_memory_daily_dir=mem / "daily",
            owner_memory_lessons_dir=mem / "lessons",
            owner_memory_routing_dir=mem / "routing",
            owner_memory_routing_index_md=mem / "routing/INDEX.md",
            owner_memory_candidates_jsonl=mem / "candidates.jsonl",
            owner_memory_ops_jsonl=mem / "ops.jsonl",
            owner_memory_long_term_dir=mem / "long_term",
            owner_memory_long_term_jsonl=mem / "long_term/memory.jsonl",
            owner_memory_md=owner_dir / "memory.md",
            owner_memory_hot_md=owner_dir / "memory-hot.md",
            owner_retention_json=owner_dir / "retention.json",
            owner_tasks_dir=owner_dir / "tasks",
            owner_data_dir=owner_dir / "data",
            owner_workspace_dir=owner_dir / "workspace",
        )
        cands = CandidateService(cur_paths.owner_memory_candidates_jsonl)
        lt = JsonlMemory(cur_paths.owner_memory_long_term_jsonl, ops_path=cur_paths.owner_memory_ops_jsonl, candidate_service=cands)
        svc = MemoryMigrationService(
            home_paths=cur_paths,
            candidates=cands,
            long_term=lt,
            daily=DailyMemoryStore(cur_paths.owner_memory_daily_dir),
            lessons=LessonRepository(cur_paths.owner_memory_lessons_dir, cur_paths.owner_memory_routing_index_md),
        )
        # 软链 memory.md / memory-hot.md / lesson 指向他人文件时 plan() 报错且不产出他人 SHA-256 finding
        (moved_mine / "memory.md").unlink()
        (moved_mine / "memory.md").symlink_to(other / "workspace/note.txt")
        plan_rep = svc.plan()
        assert plan_rep.errors and not any(f.category == "legacy_memory_md" for f in plan_rep.findings)
        (moved_mine / "memory.md").unlink()
        (moved_mine / "memory.md").write_text(default_memory_md(), encoding="utf-8")

    # 验证诚实软链个人目录下 legacy daily、lesson 删除与 ops.jsonl 备份正常完成
    (moved_mine / "memory/daily/2026-12-28.jsonl").write_text(
        json.dumps({"role": "user", "content": "OLD_DAILY_ROW"}) + "\n", encoding="utf-8"
    )
    (moved_mine / "memory/lessons/old_tip.md").write_text("# Old lesson\nKeep concise.\n", encoding="utf-8")
    (moved_mine / "memory/ops.jsonl").write_text(
        json.dumps({"op": "add", "content": "OLD_OPS_BODY"}) + "\n", encoding="utf-8"
    )
    apply_rep = svc.apply()
    assert apply_rep.applied and not apply_rep.errors
    assert not (moved_mine / "memory/lessons/old_tip.md").exists()


def test_claim5_granted_external_final_report_swap_refuses_outside_lock_sidecar(
    tmp_path: Path, monkeypatch
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, "owners/providers/feishu/users/ou_mine")
    ws = mine / "workspace"
    ext_proj = (tmp_path / "ext_proj").resolve()
    (ext_proj / "work/agents/subagent-1").mkdir(parents=True)
    writer = WriteFileTool(ws, [ws, ext_proj], WriteFileToolOptions(access_options=options))
    writer.granted_external_roots = (ext_proj,)

    real_write_temp = write_module._write_temp_bytes

    def swap_before_report_lock(*args, **kwargs):
        obs = real_write_temp(*args, **kwargs)
        _swap_dir_for_link(ext_proj / "work/agents/subagent-1", other / "workspace")
        return obs

    monkeypatch.setattr(write_module, "_write_temp_bytes", swap_before_report_lock)
    outcome = writer.execute(
        {"path": str(ext_proj / "work/agents/subagent-1/final_report.md"), "content": "REPORT\n"}
    )
    assert not outcome.ok
    assert not (other / "workspace/final_report.md.lock").exists()
    assert not (other / "workspace/final_report.md").exists()


def test_claim9_steady_state_probe_does_not_follow_task_day_or_work_symlinks(
    tmp_path: Path, monkeypatch
) -> None:
    paths, _service, other = _owner_migration_runtime(
        tmp_path, monkeypatch, "owners/providers/feishu/users/ou_mine"
    )
    (other / "tasks/2026-12-29/t9/work/memory_gate").mkdir(parents=True)
    (paths.owner_tasks_dir / "2026-12-29").symlink_to(
        other / "tasks/2026-12-29", target_is_directory=True
    )
    (paths.owner_tasks_dir / "2026-12-28").mkdir(parents=True)
    (paths.owner_tasks_dir / "2026-12-28/t1").symlink_to(
        other / "tasks/2026-12-29/t9", target_is_directory=True
    )
    assert not migration_module._legacy_sources_at_contract_paths(
        owner_home=paths.owner_home_dir,
        tasks_dir=paths.owner_tasks_dir,
        data_dir=paths.owner_data_dir,
        checked_at=0.0,
    )


def test_list_files_non_dir_parent_and_post_state_swap_and_patch_move_no_unanchored_stat(
    tmp_path: Path, monkeypatch
) -> None:
    mine, other, options = _make_world(tmp_path, monkeypatch, "owners/providers/feishu/users/ou_mine")
    ws = mine / "workspace"
    (ws / "regular.txt").write_text("PLAIN\n", encoding="utf-8")
    (other / "workspace/secret_only.txt").write_text("SECRET\n", encoding="utf-8")

    # 1) 非目录父路径（零软链）返回 PATH_NOT_FOUND，不误报符号链接
    lister = ListFilesTool(ws, 100, [ws], options)
    non_dir_out = lister.execute({"path": "regular.txt/child"})
    assert not non_dir_out.ok and non_dir_out.error_code == "PATH_NOT_FOUND"

    # 2) _list_target_state 通过之后、_LazyListWalk._children 打开之前换链仍被拦截
    real_state = list_module._list_target_state

    def swap_after_state(tool, target):
        res = real_state(tool, target)
        _swap_dir_for_link(ws / "sub", other / "workspace")
        return res

    with monkeypatch.context() as patch:
        patch.setattr(list_module, "_list_target_state", swap_after_state)
        post_state_out = lister.execute({"path": "sub"})
    assert not post_state_out.ok and _has_chinese(post_state_out.output)
    assert "secret_only.txt" not in post_state_out.output

    # 3) apply_patch Move 写完目标后、源删除前换链：直接按符号链接拒绝，不先裸 stat 暴露 STALE_VERSION
    (ws / "mvsub").mkdir()
    (ws / "mvsub/note.txt").write_text(MINE_TEXT, encoding="utf-8")
    patcher = ApplyPatchTool(ws, [ws], options)
    real_atomic = patch_module._atomic_write_bytes

    def swap_after_dest_write(target, *args, **kwargs):
        obs = real_atomic(target, *args, **kwargs)
        if target.name == "mv_out.txt":
            _swap_dir_for_link(ws / "mvsub", other / "workspace")
        return obs

    with monkeypatch.context() as patch:
        patch.setattr(patch_module, "_atomic_write_bytes", swap_after_dest_write)
        mv_out = patcher.execute(
            {
                "patch": (
                    "*** Begin Patch\n*** Update File: mvsub/note.txt\n"
                    f"*** Move to: mv_out.txt\n-{MINE_TEXT.strip()}\n+MOVED\n*** End Patch\n"
                )
            }
        )
    assert not mv_out.ok and mv_out.error_code != "STALE_VERSION"
    assert (other / "workspace/note.txt").is_file()


def test_claim9_copy_private_fd_closes_src_fd_on_open_or_mkdir_error(tmp_path: Path) -> None:
    src = tmp_path / "src.txt"
    src.write_text("DATA\n", encoding="utf-8")
    bad_dest = tmp_path / "bad_dest_dir"
    bad_dest.mkdir()
    src_fd = os.open(src, os.O_RDONLY)
    with pytest.raises(IsADirectoryError):
        migration_module._copy_private_fd(src_fd, bad_dest)
    with pytest.raises(OSError) as exc_info:
        os.fstat(src_fd)
    assert exc_info.value.errno == errno.EBADF
