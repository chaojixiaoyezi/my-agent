"""验证宿主在个人目录内按已打开目录句柄逐级无跟随读写（claims 15, 17, 19, 22）。"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import channel_message_tool as msg_tool_mod
from agent_py_agent.agent.capability import skill_service as skill_service_mod
from agent_py_agent.agent.capability.skill_service import SkillsService
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation import background_delivery as bg_delivery_mod
from agent_py_agent.agent.conversation.channels import ChannelAttachment
from agent_py_agent.agent.memory_store import retention_apply as retention_apply_mod
from agent_py_agent.agent.memory_store import retention_scan as retention_scan_mod
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention_models import (
    MemoryRetentionAction,
    MemoryRetentionReport,
)
from agent_py_agent.agent.tooling.host_output_redaction import TurnCredentialRedaction
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.workflows import script_runner as script_runner_mod
from agent_py_agent.agent.workflows.script_runner import ScriptRunner

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录句柄与符号链接")

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)


def _write_skill(root: Path, name: str, description: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n按步骤处理。\n",
        encoding="utf-8",
    )
    return path


def _two_owners(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    base = tmp_path.resolve() / "home"
    shared = base / "shared" / "skills"
    builtin = base / "shared" / "builtin"
    shared.mkdir(parents=True)
    builtin.mkdir(parents=True)
    alice = base / "owners" / "providers" / "feishu" / "users" / "ou_alice"
    bob = base / "owners" / "providers" / "feishu" / "users" / "ou_bob"
    (alice / "workspace").mkdir(parents=True)
    (bob / "workspace").mkdir(parents=True)
    return alice, bob, shared, builtin


def _save_echo_script(owner_home: Path) -> ScriptRunner:
    runner = ScriptRunner(owner_home, workspace_root=owner_home / "workspace", use_sandbox=False)
    saved = ScriptsTool(owner_home, workspace_root=owner_home / "workspace", runner=runner).execute(
        {
            "action": "save",
            "effects": "read_only",
            "script_id": "echo_ok",
            "description": "返回固定结构",
            "code": 'print(\'{"ok": true}\')\n',
        }
    )
    assert saved.ok, saved.output
    return runner


def test_claim15_skill_discovery_refuses_midflight_and_root_outside_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice, bob, shared, builtin = _two_owners(tmp_path)
    _write_skill(alice / "workspace" / ".agents" / "skills", "good", "alice-good")
    swapped_md = _write_skill(alice / "workspace" / ".agents" / "skills", "swapped", "alice-initial")
    _write_skill(bob / "skills", "swapped", "bob-private-record")

    _write_skill(alice / "workspace" / "local_skill_defs", "in_folder", "alice-internal-link")
    (alice / "workspace" / ".agent").mkdir(parents=True)
    (alice / "workspace" / ".agent" / "skills").symlink_to(
        alice / "workspace" / "local_skill_defs", target_is_directory=True
    )
    (alice / "learned").symlink_to(bob / "skills", target_is_directory=True)

    orig_identity = skill_service_mod._skill_directory_identity
    swapped_once = False

    def swap_between_check_and_read(root, path, **kwargs):
        nonlocal swapped_once
        result = orig_identity(root, path, **kwargs)
        if not swapped_once and Path(path) == swapped_md:
            swapped_once = True
            skill_dir = swapped_md.parent
            skill_dir.rename(skill_dir.with_name("swapped_orig"))
            skill_dir.symlink_to(bob / "skills" / "swapped", target_is_directory=True)
        return result

    monkeypatch.setattr(skill_service_mod, "_skill_directory_identity", swap_between_check_and_read)

    service = SkillsService(
        home_paths=SimpleNamespace(
            owner_home_dir=alice,
            shared_skills_dir=shared,
            shared_builtin_dir=builtin,
        ),
        workspace_root=alice / "workspace",
        policy_provider=lambda: SimpleNamespace(
            owner_id="feishu/ou_alice",
            skills_enabled=True,
            enabled_skill_sources=("workspace", "owner", "shared", "builtin"),
            enabled_shared_skills=(),
            disabled_skills=(),
        ),
    )
    snapshot = service.snapshot_for(alice / "workspace", force_reload=True)
    assert swapped_once
    descriptions = {entry.description for entry in snapshot.entries}
    assert "bob-private-record" not in descriptions
    assert "alice-good" in descriptions
    assert "alice-internal-link" in descriptions
    escape_errors = [err for err in snapshot.errors if err.code == "SKILL_PATH_ESCAPE"]
    assert len(escape_errors) >= 2

    # 符号链接部署的家目录及搬迁后留下软链接的项目目录仍正常发现技能。
    moved_project = tmp_path.resolve() / "moved_project"
    _write_skill(moved_project / ".agents" / "skills", "moved_ok", "moved-project-skill")
    project_link = tmp_path.resolve() / "project_link"
    project_link.symlink_to(moved_project, target_is_directory=True)
    moved_snap = service.snapshot_for(project_link, force_reload=True)
    assert "moved-project-skill" in {entry.description for entry in moved_snap.entries}


def test_claim17_script_runner_staging_create_uses_directory_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice, bob, _shared, _builtin = _two_owners(tmp_path)
    bob_inbox = bob / "inbox"
    bob_inbox.mkdir(parents=True)
    runner = _save_echo_script(alice)
    exec_dir, moved = alice / "tmp" / "script_exec", alice / "tmp" / "script_exec_orig"
    real_mkdir, seen = os.mkdir, []

    def swap_then_create(path, mode=0o777, *, dir_fd=None):
        fresh = Path(path).name.startswith("echo_ok_")
        if fresh:
            exec_dir.rename(moved)
            exec_dir.symlink_to(bob_inbox, target_is_directory=True)
        real_mkdir(path, mode, dir_fd=dir_fd)
        if fresh:
            seen.append((sorted(item.name for item in bob_inbox.iterdir()), [item.name for item in moved.iterdir()]))

    with monkeypatch.context() as mp:
        mp.setattr(os, "mkdir", swap_then_create)
        result = runner.run_script("echo_ok", record_summary=False)

    assert not result.ok and len(seen) == 1
    in_bob, in_alice = seen[0]
    assert in_bob == [] and len(in_alice) == 1
    assert list(bob_inbox.iterdir()) == [] and list(moved.iterdir()) == []


def test_claim17_script_runner_staging_cleanup_uses_directory_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice, bob, _shared, _builtin = _two_owners(tmp_path)
    bob_inbox = bob / "inbox"
    bob_inbox.mkdir(parents=True)
    runner = _save_echo_script(alice)

    orig_execute = script_runner_mod._execute
    victim_keep: Path | None = None

    def swap_before_teardown(command, cwd, env, input_json, timeout, capture):
        nonlocal victim_keep
        res = orig_execute(command, cwd, env, input_json, timeout, capture)
        scratch = Path(capture["scratch_folder"])
        victim_dir = bob_inbox / scratch.name
        victim_dir.mkdir(parents=True)
        victim_keep = victim_dir / "keep.txt"
        victim_keep.write_text("bob-keep", encoding="utf-8")
        exec_dir = alice / "tmp" / "script_exec"
        exec_dir.rename(alice / "tmp" / "script_exec_moved")
        exec_dir.symlink_to(bob_inbox, target_is_directory=True)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(script_runner_mod, "_execute", swap_before_teardown)
        result = runner.run_script("echo_ok", record_summary=False)

    assert result.ok
    assert victim_keep is not None and victim_keep.exists()
    assert victim_keep.read_text(encoding="utf-8") == "bob-keep"


@pytest.mark.parametrize("entry", ["send", "background"])
def test_claim19_attachment_check_never_reads_another_person(tmp_path: Path, entry: str) -> None:
    alice, bob, _shared, _builtin = _two_owners(tmp_path)
    turn_red = TurnCredentialRedaction(owner_key=str(alice), thread_id="thr-1", turn_key="turn-1")
    turn_red.register_values(("CardToken9981",))
    output = alice / "tasks" / "2026-12-29" / "t1" / "output"
    output.mkdir(parents=True)
    (bob / "output").mkdir(parents=True)

    def check(path: Path):
        if entry == "send":
            item = ChannelAttachment(artifact_id="art-1", path=str(path), name=path.name, kind="text",
                                     sha256="", size_bytes=1, owner_root=str(alice))
            return msg_tool_mod._sanitize_or_block_credential_send_attachments((item,), (turn_red,))[1]
        safe, withheld = bg_delivery_mod._filter_background_credential_artifacts(
            ({"artifact_id": "art-1", "path": str(path), "name": path.name, "ok": True},), (turn_red,), owner_root=str(alice))
        return withheld[0]["reason"] if withheld else (None if safe else "nothing")

    try:
        # 别人的文件是二进制、超大、含凭据还是普通文本，回答都一样，看不出内容。
        for name, body in (("binary.csv", b"\x00x"), ("text.csv", b"a,b\n"), ("note.csv", b"CardToken9981"),
                           ("big.csv", b"a" * (9 * 1024 * 1024))):
            (bob / "output" / name).write_bytes(body)
            (output / name).symlink_to(bob / "output" / name)
            assert check(output / name) == "CREDENTIAL_ATTACHMENT_UNVERIFIABLE", name
        # 本人目录里的链接、有第二个名字的普通文件照旧放行；含凭据的照旧拦下。
        own = alice / "workspace" / "clean.csv"
        own.write_bytes(b"col\n42\n")
        (output / "linked.csv").symlink_to(own)
        os.link(own, output / "second.csv")
        assert check(output / "linked.csv") is None and check(output / "second.csv") is None
        (output / "echo.csv").write_text("CardToken9981", encoding="utf-8")
        assert check(output / "echo.csv") == "CREDENTIAL_ECHO_IN_ATTACHMENT"
    finally:
        turn_red.close()


def test_claim22_retention_delete_file_refuses_swapped_parent_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = ensure_my_agent_home(tmp_path.resolve() / "home")
    alice = Path(home.owner_home_dir)
    bob = tmp_path.resolve() / "home" / "owners" / "providers" / "feishu" / "users" / "ou_bob"
    old_ts = (NOW - timedelta(days=120)).timestamp()

    alice_tmp_file = alice / "tmp" / "batch" / "expired.txt"
    alice_tmp_file.parent.mkdir(parents=True, exist_ok=True)
    alice_tmp_file.write_text("alice-expired", encoding="utf-8")
    os.utime(alice_tmp_file, (old_ts, old_ts))

    bob_tmp_file = bob / "tmp" / "batch" / "expired.txt"
    bob_tmp_file.parent.mkdir(parents=True, exist_ok=True)
    bob_tmp_file.write_text("bob-keep-tmp", encoding="utf-8")
    os.utime(bob_tmp_file, (old_ts, old_ts))

    del_action = MemoryRetentionAction(
        action_id="act-del-tmp",
        category="tmp",
        operation="delete_file",
        path=alice_tmp_file,
        reason="expired tmp",
        source_fingerprint=retention_scan_mod.file_fingerprint(alice_tmp_file),
        cutoff_timestamp=(NOW - timedelta(days=7)).timestamp(),
    )

    orig_file_fp = retention_apply_mod.file_fingerprint
    swapped_del = False

    def swap_after_file_fp(path: Path) -> str:
        nonlocal swapped_del
        digest = orig_file_fp(path)
        if not swapped_del and Path(path) == alice_tmp_file:
            swapped_del = True
            batch_dir = alice / "tmp" / "batch"
            batch_dir.rename(alice / "tmp" / "batch_orig")
            batch_dir.symlink_to(bob / "tmp" / "batch", target_is_directory=True)
        return digest

    with monkeypatch.context() as mp:
        mp.setattr(retention_apply_mod, "file_fingerprint", swap_after_file_fp)
        del_result = retention_apply_mod._apply_action(
            home=home, action=del_action, now=NOW, allowed_external_roots=()
        )

    assert swapped_del
    assert del_result.status == "state_changed"
    assert bob_tmp_file.exists() and bob_tmp_file.read_text(encoding="utf-8") == "bob-keep-tmp"


def test_claim22_retention_move_refuses_swapped_parent_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = ensure_my_agent_home(tmp_path.resolve() / "home")
    alice = Path(home.owner_home_dir)
    bob = tmp_path.resolve() / "home" / "owners" / "providers" / "feishu" / "users" / "ou_bob"
    old_ts = (NOW - timedelta(days=120)).timestamp()
    old_iso = (NOW - timedelta(days=120)).isoformat()

    alice_task = alice / "tasks" / "2025-01-01" / "job1"
    alice_blobs = alice_task / "work" / "blobs" / "tool_outputs"
    alice_blobs.mkdir(parents=True)
    (alice_blobs / "out.txt").write_text("alice-blob", encoding="utf-8")
    state_file = alice_task / "work" / "state.json"
    write_private_json_file_atomic(
        state_file,
        {"task_id": "task-job1", "status": "DONE", "updated_at": old_iso},
    )
    os.utime(state_file, (old_ts, old_ts))
    os.utime(alice_blobs / "out.txt", (old_ts, old_ts))

    bob_blobs = bob / "tasks" / "2025-01-01" / "job1" / "work" / "blobs" / "tool_outputs"
    bob_blobs.mkdir(parents=True)
    bob_note = bob_blobs / "note.txt"
    bob_note.write_text("bob-task-record", encoding="utf-8")

    trash_dest = Path(home.owner_trash_dir) / "retention" / "tool_output" / "act-trash-job1"
    trash_action = MemoryRetentionAction(
        action_id="act-trash-job1",
        category="tool_output",
        operation="trash_tree",
        path=alice_blobs,
        reason="expired tool output",
        record_id="task-job1",
        authority_path=state_file,
        authority_status="DONE",
        authority_fingerprint=retention_scan_mod.file_fingerprint(state_file),
        source_fingerprint=retention_scan_mod.tree_fingerprint(alice_blobs),
        destination=trash_dest,
        cutoff_timestamp=(NOW - timedelta(days=30)).timestamp(),
    )

    orig_tree_fp = retention_apply_mod.tree_fingerprint
    swapped_tree = False

    def swap_after_tree_fp(path: Path) -> str:
        nonlocal swapped_tree
        digest = orig_tree_fp(path)
        if not swapped_tree and Path(path) == alice_blobs:
            swapped_tree = True
            day_dir = alice / "tasks" / "2025-01-01"
            day_dir.rename(alice / "tasks" / "2025-01-01_orig")
            day_dir.symlink_to(bob / "tasks" / "2025-01-01", target_is_directory=True)
        return digest

    plan = MemoryRetentionReport(applied=False, actions=(trash_action,), errors=())
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    with monkeypatch.context() as mp:
        mp.setattr(retention_apply_mod, "tree_fingerprint", swap_after_tree_fp)
        report = retention_apply_mod.execute_retention_plan(
            home=home, candidates=candidates, plan=plan, now=NOW
        )

    assert swapped_tree
    assert report.actions[0].status in {"failed", "state_changed"}
    assert bob_note.exists() and bob_note.read_text(encoding="utf-8") == "bob-task-record"
    assert not any(
        p.is_file() and "bob-task-record" in p.read_text(encoding="utf-8", errors="ignore")
        for p in Path(home.owner_trash_dir).rglob("*")
    )


# 函数用途: 造一条到期临时文件的删除动作。
def _expired_action(path: Path, *, days: int = 120) -> MemoryRetentionAction:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("expired", encoding="utf-8")
    old = (NOW - timedelta(days=days)).timestamp()
    os.utime(path, (old, old))
    return MemoryRetentionAction(
        action_id=f"act-{path.name}", category="tmp", operation="delete_file", path=path, reason="expired tmp",
        source_fingerprint=retention_scan_mod.file_fingerprint(path), cutoff_timestamp=(NOW - timedelta(days=7)).timestamp())


# git、uv 会在临时目录里留下硬链接文件：照样到期就清，另一个名字不受影响。
def test_expired_tmp_file_with_a_second_name_is_still_removed(tmp_path: Path) -> None:
    home = ensure_my_agent_home(tmp_path.resolve() / "home")
    kept = Path(home.owner_home_dir) / "workspace" / "object"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("expired", encoding="utf-8")
    first = Path(home.owner_home_dir) / "tmp" / "clone" / "object"
    first.parent.mkdir(parents=True, exist_ok=True)
    os.link(kept, first)
    action = _expired_action(first)
    done = retention_apply_mod._apply_action(home=home, action=action, now=NOW, allowed_external_roots=())
    assert done.status == "deleted" and not first.exists() and kept.read_text(encoding="utf-8") == "expired"


# 用户正好把旧文件夹挪去工作区保留：不能沿已打开的文件夹把它删掉。
def test_expired_tmp_file_moved_away_by_its_owner_survives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = ensure_my_agent_home(tmp_path.resolve() / "home")
    owner = Path(home.owner_home_dir)
    action = _expired_action(owner / "tmp" / "batch" / "report.txt")
    read, saved = retention_apply_mod.file_fingerprint, owner / "workspace" / "kept-batch"

    def keep_after_read(path: Path) -> str:
        digest = read(path)
        (owner / "tmp" / "batch").rename(saved)
        (owner / "tmp" / "batch").mkdir()
        return digest

    monkeypatch.setattr(retention_apply_mod, "file_fingerprint", keep_after_read)
    done = retention_apply_mod._apply_action(home=home, action=action, now=NOW, allowed_external_roots=())
    assert done.status == "state_changed" and (saved / "report.txt").read_text(encoding="utf-8") == "expired"


# 个人目录整个搬到别处的安装（路径里没有 owners/）：回收、失败后复原都和原来一样。
@pytest.mark.parametrize("broken", [False, True])
def test_trash_move_and_rollback_in_a_relocated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken) -> None:
    moved_home = tmp_path.resolve() / "moved_owner_storage"
    source, payload = moved_home / "tasks" / "d" / "t" / "blobs", moved_home / "trash" / "x" / "payload"
    source.mkdir(parents=True)
    (source / "out.txt").write_text("blob", encoding="utf-8")
    payload.parent.mkdir(parents=True)
    retention_apply_mod._move_retention_payload(source, payload)
    assert not source.exists() and (payload / "out.txt").read_text(encoding="utf-8") == "blob"
    if broken:
        source.parent.rmdir()  # 复原时上级已不在，照样补齐
    assert retention_apply_mod._rollback_retention_moves([(source, payload)])
    assert (source / "out.txt").read_text(encoding="utf-8") == "blob" and not payload.exists()
