from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.plugin_host import workspace_v2_handlers as files
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.gateway_composition import portal_target
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "owner")],
                ids=["local-main", "feishu-owner"])
def repository(tmp_path, request):
    home = ensure_owner_home(tmp_path, request.param)
    context = SimpleNamespace(owner_home=home, identity=home.identity)
    root = home.workspace_dir / "repository"
    root.mkdir(parents=True)
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*args):
        subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)

    git("init", "-q", "--initial-branch=main")
    (root / "tracked.txt").write_text("before\n")
    git("add", "tracked.txt")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "initial")
    (root / "tracked.txt").write_text("after\n")
    return context, root


@pytest.mark.parametrize("action", ["workspace.git.inspect", "workspace.git.diff"])
def test_git_returns_real_status_and_diff(repository, action):
    context, root = repository
    result = portal_target(action)(context, {"workspace_dir": str(root), "path": "tracked.txt"})
    assert result["branch"] == "main"
    assert result["changed_files"] == [{"status": "M", "path": "tracked.txt"}]
    assert "-before\n+after\n" in result["diff"]
    assert result["clean"] is result["truncated"] is False


@pytest.mark.parametrize("action", ["workspace.git.inspect", "workspace.git.diff"])
@pytest.mark.parametrize("bare", [False, True], ids=["non-bare", "bare"])
def test_git_reads_only_workspace_with_external_worktree_config(repository, tmp_path, action, bare):
    context, root = repository
    outside = tmp_path / "outside-workspace"
    outside.mkdir()
    (outside / "tracked.txt").write_text("outside-content\n")
    (outside / "outside-only.txt").touch()
    (root / "workspace-only.txt").touch()
    git_dir = root / ".git"
    relative_worktree = os.path.relpath(outside, git_dir)
    with (git_dir / "config").open("a") as config:
        config.write(f'\n[core]\n\tworktree = "{relative_worktree}"\n\tbare = {str(bare).lower()}\n')

    result = portal_target(action)(context, {"workspace_dir": str(root)})
    assert result["branch"] == "main"
    assert result["changed_files"] == [
        {"status": "M", "path": "tracked.txt"},
        {"status": "??", "path": "workspace-only.txt"},
    ]
    assert "-before\n+after\n" in result["diff"]
    assert "outside-content" not in result["diff"]
    assert result["clean"] is result["truncated"] is False


def test_metadata_entry_budget_prevents_git_launch(repository, monkeypatch):
    context, root = repository
    monkeypatch.setattr(files, "_GIT_LIMITS", replace(files._GIT_LIMITS, max_entries=2))
    monkeypatch.setattr(files, "_git", lambda *args, **kwargs: pytest.fail("Git launched with unverified metadata"))
    with pytest.raises(HostAPIError) as caught:
        files.inspect_workspace_git(context, {"workspace_dir": str(root)})
    assert caught.value.code == "WORKSPACE_GIT_METADATA_LIMIT"
    assert caught.value.to_payload()["retryable"] is True


def test_metadata_time_counts_toward_request_budget(repository, monkeypatch):
    context, root = repository
    now = 0
    original = files._stat

    def stat_with_elapsed_time(*args, **kwargs):
        nonlocal now
        result = original(*args, **kwargs)
        now = 6
        return result

    monkeypatch.setattr(files, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(files, "_stat", stat_with_elapsed_time)
    monkeypatch.setattr(files, "_git", lambda *args, **kwargs: pytest.fail("Git launched after metadata deadline"))
    with pytest.raises(HostAPIError) as caught:
        files.inspect_workspace_git(context, {"workspace_dir": str(root)})
    assert caught.value.code == "WORKSPACE_GIT_TIMEOUT"
    assert caught.value.to_payload()["retryable"] is True


def test_status_and_diff_share_deadline(repository, monkeypatch):
    context, root = repository
    now = 10
    deadlines = []

    def git(_descriptor, arguments, deadline=None):
        nonlocal now
        deadlines.append(deadline)
        if arguments[0] == "status":
            now = 14
            return "## main\x00", False
        return "", False

    monkeypatch.setattr(files, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(files, "_git", git)
    files.inspect_workspace_git(context, {"workspace_dir": str(root)})
    assert deadlines == [15, 15]


def test_both_metadata_passes_charge_one_entry_budget(repository, monkeypatch):
    context, root = repository
    entry_count = sum(len(dirs) + len(files) for _, dirs, files in os.walk(root / ".git"))
    monkeypatch.setattr(files, "_GIT_LIMITS", replace(files._GIT_LIMITS, max_entries=entry_count))
    commands = []

    def git(_descriptor, arguments, _deadline):
        commands.append(arguments[0])
        return "## main\x00", False

    monkeypatch.setattr(files, "_git", git)
    with pytest.raises(HostAPIError) as caught:
        files.inspect_workspace_git(context, {"workspace_dir": str(root)})
    assert caught.value.code == "WORKSPACE_GIT_METADATA_LIMIT"
    assert commands == ["status"]
