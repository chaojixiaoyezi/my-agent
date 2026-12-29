"""Tests for fs-cut1: PathAccessPolicy root resolution memo/cache and single path_policy evaluation."""

from __future__ import annotations

import os
import pwd
from pathlib import Path

import pytest

from agent_py_agent.agent import path_access_policy
from agent_py_agent.agent.capability._agents_contract_fields import AgentsContractError
from agent_py_agent.agent.capability.agents_source_local import require_local_permission
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.settings import AgentConfig


def _deep_base(tmp_path: Path) -> Path:
    base = tmp_path / "d1" / "d2" / "d3" / "d4" / "d5"
    base.mkdir(parents=True, exist_ok=True)
    return base


def test_same_answers_local_main_and_feishu_owner_allowed_and_refused(tmp_path: Path, monkeypatch) -> None:
    base = _deep_base(tmp_path)
    user_home = base / "os_home"
    (user_home / ".ssh").mkdir(parents=True)
    (user_home / "project").mkdir(parents=True)
    agent_home = base / "my_agent_home"
    feishu_owner = agent_home / "owners" / "providers" / "feishu" / "users" / "ou_synth_cut1"
    other_owner = agent_home / "owners" / "providers" / "feishu" / "users" / "ou_synth_other"
    feishu_ws = feishu_owner / "workspace"
    feishu_ws.mkdir(parents=True)
    other_owner.mkdir(parents=True)
    (agent_home / "shared" / "skills" / "demo").mkdir(parents=True)

    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("MY_AGENT_HOME", str(agent_home))

    for _ in range(2):
        local_policy = PathAccessPolicy.from_values(
            mode="normal",
            workspace_roots=[str(user_home / "project")],
        )
        assert local_policy.check(user_home / "project" / "main.py").allowed is True
        assert local_policy.check(agent_home / "owners" / "local" / "main" / "SOUL.md").allowed is True
        ssh_decision = local_policy.check(user_home / ".ssh" / "id_ed25519")
        assert ssh_decision.allowed is False and ssh_decision.code == "PATH_DANGEROUS_ROOT_BLOCKED"
        etc_decision = local_policy.check("/etc/passwd")
        assert etc_decision.allowed is False and etc_decision.code == "PATH_DANGEROUS_ROOT_BLOCKED"

        feishu_policy = PathAccessPolicy.from_values(
            mode="normal",
            owner_scope_root=str(feishu_owner),
            workspace_roots=[str(feishu_ws)],
        )
        assert feishu_policy.check(feishu_owner / "SOUL.md").allowed is True
        assert feishu_policy.check(feishu_ws / "notes.md").allowed is True
        assert feishu_policy.check(agent_home / "shared" / "skills" / "demo" / "SKILL.md").allowed is True
        cross = feishu_policy.check(other_owner / "SOUL.md")
        assert cross.allowed is False and cross.code == "PATH_CROSS_OWNER_BLOCKED"
        host_home_leak = feishu_policy.check(user_home / "project" / "main.py")
        assert host_home_leak.allowed is False


def test_same_answers_home_child_symlink_and_require_local_permission(tmp_path: Path, monkeypatch) -> None:
    base = _deep_base(tmp_path)
    user_home = base / "sym_home"
    user_home.mkdir(parents=True)
    real_ssh = base / "external_ssh_store"
    real_ssh.mkdir(parents=True)
    (user_home / ".ssh").symlink_to(real_ssh)

    agent_home = base / "agent_data"
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("MY_AGENT_HOME", str(agent_home))

    policy = PathAccessPolicy.from_values(mode="normal")
    assert policy.check(real_ssh / "authorized_keys").allowed is False
    assert policy.check(user_home / ".ssh" / "authorized_keys").allowed is False

    local_agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(agent_home),
            prompt_files=[],
            enable_tools=False,
            enable_self_learning=False,
        ),
        base / "local_ws",
    )
    local_repo = local_agent.persona_repository.agents_source
    allowed_doc = local_repo.owner_home / "team_rules.md"
    allowed_doc.write_text("# rules\n", encoding="utf-8")
    require_local_permission(local_repo, allowed_doc)
    with pytest.raises(AgentsContractError) as exc_info:
        require_local_permission(local_repo, local_repo.owner_home / "config" / "capability_config.yaml")
    assert exc_info.value.code == "AGENTS_SOURCE_CONTROL_PATH_FORBIDDEN"
    with pytest.raises(AgentsContractError) as danger_exc:
        require_local_permission(local_repo, Path("/etc/passwd"))
    assert danger_exc.value.code == "AGENTS_SOURCE_PERMISSION_REVOKED"

    feishu_agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(agent_home),
            prompt_files=[],
            my_agent_owner_provider="feishu",
            my_agent_owner_kind="user",
            my_agent_owner_id="ou_synth_cut1",
            enable_tools=False,
            enable_self_learning=False,
        ),
        base / "feishu_ws",
    )
    feishu_repo = feishu_agent.persona_repository.agents_source
    feishu_doc = feishu_repo.owner_home / "feishu_rules.md"
    feishu_doc.write_text("# feishu rules\n", encoding="utf-8")
    require_local_permission(feishu_repo, feishu_doc)
    with pytest.raises(AgentsContractError) as cross_exc:
        require_local_permission(feishu_repo, allowed_doc)
    assert cross_exc.value.code == "AGENTS_SOURCE_PERMISSION_REVOKED"


def test_no_stale_answers_when_deep_directory_replaced_by_symlink(tmp_path: Path, monkeypatch) -> None:
    base = _deep_base(tmp_path)
    user_home = base / "home_dir"
    user_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user_home))

    danger_a = base / "guarded_root"
    danger_b = base / "redirected_root"
    danger_a.mkdir(parents=True)
    danger_b.mkdir(parents=True)

    p1 = PathAccessPolicy.from_values(mode="normal", dangerous_roots=[str(danger_a)])
    assert p1.check(danger_a / "item.txt").allowed is False
    assert p1.check(danger_b / "item.txt").allowed is True

    # Case 1: directory removed and replaced by symlink to another directory (different inode).
    danger_a.rmdir()
    danger_a.symlink_to(danger_b)
    p2 = PathAccessPolicy.from_values(mode="normal", dangerous_roots=[str(danger_a)])
    assert p2.dangerous_roots == (danger_b.resolve(),)
    assert p2.check(danger_b / "item.txt").allowed is False

    # Case 2: real directory moved and replaced at original path by symlink to moved self (SAME inode via stat()).
    same_inode_dir = base / "same_inode_root"
    moved_dir = base / "same_inode_moved"
    same_inode_dir.mkdir(parents=True)
    p3 = PathAccessPolicy.from_values(mode="normal", dangerous_roots=[str(same_inode_dir)])
    assert p3.dangerous_roots == (same_inode_dir.resolve(),)

    same_inode_dir.rename(moved_dir)
    same_inode_dir.symlink_to(moved_dir)
    p4 = PathAccessPolicy.from_values(mode="normal", dangerous_roots=[str(same_inode_dir)])
    assert p4.dangerous_roots == (moved_dir.resolve(),)
    assert p4.check(moved_dir / "secret.key").allowed is False


def test_no_stale_answers_when_directory_recreated_with_new_inode_or_non_directory(
    tmp_path: Path, monkeypatch
) -> None:
    base = _deep_base(tmp_path)
    monkeypatch.setenv("HOME", str(base / "h"))
    (base / "h").mkdir(parents=True)

    slot = base / "recreated_slot"
    target_v1 = base / "target_v1"
    target_v2 = base / "target_v2"
    target_v1.mkdir(parents=True)
    target_v2.mkdir(parents=True)
    slot.mkdir(parents=True)
    old_ino = slot.stat().st_ino

    p1 = PathAccessPolicy.from_values(mode="normal", workspace_roots=[str(slot)])
    assert p1.workspace_roots == (slot.resolve(),)

    retired = base / "retired_slot"
    slot.rename(retired)
    slot.mkdir(parents=True)
    assert slot.stat().st_ino != old_ino
    p2 = PathAccessPolicy.from_values(mode="normal", workspace_roots=[str(slot)])
    assert p2.workspace_roots == (slot.resolve(),)

    # Replace directory with a regular file: must still match Path.resolve(strict=False) without returning stale dir.
    slot.rmdir()
    slot.write_text("not a dir", encoding="utf-8")
    p3 = PathAccessPolicy.from_values(mode="normal", workspace_roots=[str(slot)])
    assert p3.workspace_roots == (slot.resolve(strict=False),)


def test_no_stale_answers_when_home_or_userprofile_changes(tmp_path: Path, monkeypatch) -> None:
    base = _deep_base(tmp_path)
    home_a = base / "home_alpha"
    home_b = base / "home_bravo"
    prof_a = base / "prof_alpha"
    prof_b = base / "prof_bravo"
    for folder in (home_a / ".ssh", home_b / ".ssh", prof_a / "keys", prof_b / "keys"):
        folder.mkdir(parents=True)

    monkeypatch.delenv("MY_AGENT_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home_a))
    monkeypatch.setenv("USERPROFILE", str(prof_a))
    roots_spec = ["~/.ssh", "$USERPROFILE/keys"]

    first = PathAccessPolicy.from_values(mode="normal", dangerous_roots=roots_spec)
    assert first.check(home_a / ".ssh" / "k").allowed is False
    assert first.check(prof_a / "keys" / "k").allowed is False
    assert first.check(home_b / ".ssh" / "k").allowed is True
    assert first.check(prof_b / "keys" / "k").allowed is True

    monkeypatch.setenv("HOME", str(home_b))
    monkeypatch.setenv("USERPROFILE", str(prof_b))
    second = PathAccessPolicy.from_values(mode="normal", dangerous_roots=roots_spec)
    assert second.check(home_b / ".ssh" / "k").allowed is False
    assert second.check(prof_b / "keys" / "k").allowed is False
    assert second.check(home_a / ".ssh" / "k").allowed is True
    assert second.check(prof_a / "keys" / "k").allowed is True


def test_no_stale_answers_when_uid_changes_with_home_unset(tmp_path: Path, monkeypatch) -> None:
    base = _deep_base(tmp_path)
    home_u1 = base / "uid_4101_home"
    home_u2 = base / "uid_4102_home"
    (home_u1 / ".ssh").mkdir(parents=True)
    (home_u2 / ".ssh").mkdir(parents=True)

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("MY_AGENT_HOME", raising=False)

    current_uid = [4101]
    pw_dirs = {4101: str(home_u1), 4102: str(home_u2)}

    def fake_getpwuid(uid: int):
        directory = pw_dirs[uid]
        return pwd.struct_passwd(("synth", "x", uid, uid, "", directory, "/bin/sh"))

    monkeypatch.setattr(os, "getuid", lambda: current_uid[0])
    monkeypatch.setattr(pwd, "getpwuid", fake_getpwuid)

    p_u1 = PathAccessPolicy.from_values(mode="normal", dangerous_roots=["~/.ssh"])
    assert p_u1.check(home_u1 / ".ssh" / "id_rsa").allowed is False
    assert p_u1.check(home_u2 / ".ssh" / "id_rsa").allowed is True

    current_uid[0] = 4102
    p_u2 = PathAccessPolicy.from_values(mode="normal", dangerous_roots=["~/.ssh"])
    assert p_u2.check(home_u2 / ".ssh" / "id_rsa").allowed is False
    assert p_u2.check(home_u1 / ".ssh" / "id_rsa").allowed is True


def test_regression_guard_realpath_and_policy_property_counts(tmp_path: Path, monkeypatch) -> None:
    base = _deep_base(tmp_path)
    user_home = base / "bench_home"
    for sub in (".ssh", ".gnupg", ".aws", ".kube", ".docker", "ws"):
        (user_home / sub).mkdir(parents=True)
    agent_home = base / "bench_agent_home"
    feishu_owner = agent_home / "owners" / "providers" / "feishu" / "users" / "ou_synth_cut1"
    feishu_ws = feishu_owner / "workspace"
    feishu_ws.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("MY_AGENT_HOME", str(agent_home))

    # Warm once for both local/main and Feishu owner scope.
    PathAccessPolicy.from_values(mode="normal", workspace_roots=[str(user_home / "ws")])
    PathAccessPolicy.from_values(
        mode="normal",
        owner_scope_root=str(feishu_owner),
        workspace_roots=[str(feishu_ws)],
    )

    real_realpath = os.path.realpath
    realpath_calls = [0]

    def spy_realpath(target, *args, **kwargs):
        realpath_calls[0] += 1
        return real_realpath(target, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", spy_realpath)

    realpath_calls[0] = 0
    PathAccessPolicy.from_values(mode="normal", workspace_roots=[str(user_home / "ws")])
    local_realpath_count = realpath_calls[0]

    realpath_calls[0] = 0
    PathAccessPolicy.from_values(
        mode="normal",
        owner_scope_root=str(feishu_owner),
        workspace_roots=[str(feishu_ws)],
    )
    feishu_realpath_count = realpath_calls[0]

    # Without cut1, each from_values calls os.path.realpath 18 times (15 dangerous roots + home + data_root/scope + ws).
    # With cut1, deep home/agent_home/scope/ws hit _RESOLVED_ROOT_DIRS and the 5 ~/.* roots resolve via 1 lstat in memo,
    # leaving only the 10 shallow system dangerous_roots (/etc, /bin, ...).
    assert local_realpath_count <= 10, f"expected <=10 realpath calls on warm local/main, got {local_realpath_count}"
    assert feishu_realpath_count <= 10, f"expected <=10 realpath calls on warm feishu owner, got {feishu_realpath_count}"

    # Verify require_local_permission evaluates repository.path_policy once instead of twice.
    policy = PathAccessPolicy.from_values(mode="normal", agent_home_root=str(agent_home))
    doc = agent_home / "owners" / "local" / "main" / "NOTES.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("ok\n", encoding="utf-8")

    eval_count = [0]

    class _CountingRepo:
        owner_home = doc.parent
        _path_policy = policy
        _check_owner_permissions = None

        @property
        def path_policy(self):
            eval_count[0] += 1
            return policy

    require_local_permission(_CountingRepo(), doc)
    assert eval_count[0] == 1, f"expected 1 path_policy evaluation, got {eval_count[0]}"
    assert hasattr(path_access_policy, "_RESOLVED_ROOT_DIRS")


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_p2_2_no_stale_target_on_symlink_to_bind_mount_swap_and_single_home_read(
    tmp_path: Path, monkeypatch, owner_kind: str
) -> None:
    base = _deep_base(tmp_path)
    user_home = base / "p22_home"
    user_home.mkdir(parents=True)
    agent_home = base / "p22_agent_home"
    feishu_owner = agent_home / "owners" / "providers" / "feishu" / "users" / "ou_synth_p22"
    feishu_owner.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("MY_AGENT_HOME", str(agent_home))

    real_target = base / "bind_source_dir"
    real_target.mkdir(parents=True)
    raw_link = base / f"mount_slot_{owner_kind}"
    raw_link.symlink_to(real_target)
    assert len(raw_link.parts) >= 8

    scope_arg = None if owner_kind == "local" else str(feishu_owner)
    first = PathAccessPolicy.from_values(
        mode="normal",
        owner_scope_root=scope_arg,
        workspace_roots=[str(raw_link)],
    )
    assert first.workspace_roots == (real_target.resolve(),)

    # Simulate Linux replacing symlink raw_link with a directory + bind mount of real_target:
    # raw_link is now a real directory whose realpath is raw_link, while os.stat(raw_link) shares real_target's (dev, ino).
    target_stat = os.stat(real_target)
    raw_link.unlink()
    raw_link.mkdir()
    expected_mount_path = raw_link.resolve()
    assert expected_mount_path != real_target.resolve()

    orig_stat = os.stat

    def bind_mount_stat(path, *args, **kwargs):
        if not kwargs.get("dir_fd") and kwargs.get("follow_symlinks", True) and Path(path) == raw_link:
            return target_stat
        return orig_stat(path, *args, **kwargs)

    home_reads = [0]
    orig_home = Path.home

    def counting_home():
        home_reads[0] += 1
        return orig_home()

    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", bind_mount_stat)
        mp.setattr(Path, "home", staticmethod(counting_home))
        second = PathAccessPolicy.from_values(
            mode="normal",
            owner_scope_root=scope_arg,
            workspace_roots=[str(raw_link)],
        )

    assert second.workspace_roots == (expected_mount_path,)
    assert str(raw_link) not in path_access_policy._RESOLVED_ROOT_DIRS or (
        path_access_policy._RESOLVED_ROOT_DIRS[str(raw_link)][0] == expected_mount_path
    )
    assert home_reads[0] <= 1, f"expected Path.home() to be read at most once per from_values, got {home_reads[0]}"
