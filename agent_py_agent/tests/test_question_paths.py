"""同一步只问一次目录身份。执行、换步和自己改名后仍按磁盘裁决。"""
import os
import sys
from collections import Counter
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.agent_core._tool_loop_service import _conversation_visible_write_roots
from agent_py_agent.agent.capability import agents_source_files as source
from agent_py_agent.agent.common import step_looks as looks
from agent_py_agent.agent.common.home_paths import canonical_task_root
from agent_py_agent.agent.common.process_spawn import spawn_run
from agent_py_agent.agent.contracts.gates import path_url_command as gates
from agent_py_agent.agent.conversation import workspace_context as workspace
from agent_py_agent.agent.conversation.workspace_paths import validated_durable_work_path
from agent_py_agent.agent.io.sqlite_scope import release_idle_scope_connections
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.subagents import role_templates as roles
from agent_py_agent.agent.tooling import _filesystem_read as files
from agent_py_agent.agent.tooling.workspace_scopes import authoritative_workspace_scopes
from agent_py_agent.agent.tooling.write_boundary import resolved_write_roots
from agent_py_agent.agent.user_space import owner_policy

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要真实目录句柄和符号链接")


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_qpath"])
def owner(tmp_path, request):
    home = tmp_path.resolve() / "owners" / request.param
    (home / "runs/day/key").mkdir(parents=True)
    return home


@pytest.fixture(params=[1000, 10000])
def n(request):
    return request.param


def _count_lookups(monkeypatch):
    calls, original = Counter(), os.lstat

    def count(path, **options):
        calls[str(path)] += 1
        return original(path, **options)

    monkeypatch.setattr(os, "lstat", count)
    return calls


def _views(owner, target):
    policy = SimpleNamespace(resource_scopes=SimpleNamespace(mode="from_arguments", parameter_names=["path"]))
    scopes = authoritative_workspace_scopes(workspace_root=owner, write_boundary={}, policy=policy, arguments={"path": str(target)})
    visible = _conversation_visible_write_roots({"allowed_write_roots": [str(target)]}, str(owner / "tasks"))
    return scopes, visible


def test_one_look_per_level(owner, monkeypatch, n):
    task = owner / "runs/day/key"
    calls = _count_lookups(monkeypatch)
    with sqlite_wakeup():
        for _ in range(n):
            assert len(tuple(looks.path_chain(task))) == len(task.parts)
            assert looks.step_real_path(owner, strict=True) == owner
            assert looks.workspace_roots(owner, [task, owner, str(task)]) == [owner, task]
            assert _views(owner, task) == ((f"workspace:{task}",), [str(task)])
    assert calls == Counter(map(str, (*task.parents, task, owner / "tasks")))


@pytest.mark.parametrize("boundary", ["step", "tool", "write", "helper"])
def test_repointed_parent(owner, boundary):
    task, other = owner / "runs/day/key", owner.parents[1] / "elsewhere"
    other.mkdir()
    (task / "file").write_bytes(b"mine")
    (other / "file").write_bytes(b"other")
    tool = files.ReadFileTool(owner, 1024, access_options=files.FileSystemAccessOptions(owner_scope_root=str(owner)))
    gate = gates.PathUrlCommandFacts({"path": str(task / "file")}, owner, owner_scope_root=str(owner))
    roots = {"allowed_write_roots": [str(task)]}
    with sqlite_wakeup():
        assert tool.resolve_path(task / "file") == task / "file"
        assert gates.evaluate_path_url_command_gate(gate).allowed
        assert resolved_write_roots(roots, owner) == [task]
        assert _views(owner, task) == ((f"workspace:{task}",), [str(task)])
        assert source.read_source_bytes(task / "file")[0] == b"mine"
        assert canonical_task_root(owner, task) == (owner / "runs", task)
        assert validated_durable_work_path(owner, task, "task") == task
        def swap(params=None, context=None):
            from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

            task.rename(owner / "old")
            task.symlink_to(other)
            return ToolHandlerOutcome("swap", True, "ok")

        if boundary == "helper":
            with looks.one_step(False):
                spawn_run([sys.executable, "-I", "-c",
                           "import os,sys; p,t=sys.argv[1:]; os.rename(p,p+'.old'); os.symlink(t,p)", task, other], check=True)
        elif boundary == "tool":
            from agent_py_agent.agent.tooling import registry_invoke as registry

            request = registry.AuthorizedToolDispatchRequest("swap", SimpleNamespace(execute_scoped=swap), {}, owner, None,
                invocation_context=registry.ToolInvocationContext(runtime_snapshot=None))
            assert registry.execute_authorized_tool(request).output == "ok"
        else:
            swap()
        with pytest.raises(files.PathAccessError):
            tool.resolve_path(task / "file")
        assert not gates.evaluate_path_url_command_gate(gate).allowed
        assert resolved_write_roots(roots, owner) == [other]
        with pytest.raises(source.AgentsContractError):
            with source.source_descriptor(task / "file", writable=True):
                pytest.fail("不能写入换链后的文件")
        assert canonical_task_root(owner, task) is None
        with pytest.raises(ValueError, match="outside"):
            validated_durable_work_path(owner, task, "task")
        if boundary == "write":
            looks.forget_file(task)
        if boundary != "step":
            assert _views(owner, task) == ((f"workspace:{other}",), [str(other)])
    with sqlite_wakeup():
        with pytest.raises(files.PathAccessError):
            tool.resolve_path(task / "file")
        assert not gates.evaluate_path_url_command_gate(gate).allowed
        assert _views(owner, task) == ((f"workspace:{other}",), [str(other)])
        with pytest.raises(source.AgentsContractError):
            source.read_source_bytes(task / "file")
        assert looks.workspace_roots(owner, [task]) == [owner, other]
        assert (other / "file").read_bytes() == b"other"


def test_check_and_use_share_one_resolution(owner, monkeypatch, n):
    path = owner / "runs/day/key/record"
    path.touch()
    tool = files.ReadFileTool(owner, 1024, access_options=files.FileSystemAccessOptions(owner_scope_root=str(owner)))
    calls, resolve = Counter(), policy._resolve_access_leaf

    def count(target, home):
        calls[target] += 1
        return resolve(target, home)

    monkeypatch.setattr(policy, "_resolve_access_leaf", count)
    with sqlite_wakeup():
        for _ in range(n):
            assert tool.resolve_path(path) == path
    assert calls == {path: n}


def test_system_roots_shared_but_owner_link_live(owner, monkeypatch, n):
    calls, resolve = [], policy.real_path
    monkeypatch.setattr(policy, "real_path", lambda path: calls.append(path) or resolve(path))
    link, before, after = owner / "danger", owner / "runs", owner / "runs/day"
    link.symlink_to(before)
    expected = resolve("/usr")
    with sqlite_wakeup():
        for _ in range(n):
            assert policy._resolve_dangerous_roots(("/usr", "/usr"), {}) == (expected,)
        assert calls == ["/usr"]
        siblings = ("/var/db", "/var/root", "/usr/bin", "/usr/sbin")
        actual = tuple(resolve(name) for name in siblings)
        for _ in range(n):
            assert policy._resolve_dangerous_roots(siblings, {}) == actual
        assert calls.count("/var") == calls.count("/usr") == 1
        assert policy._resolve_dangerous_roots((link,), {}) == (before,)
        link.unlink()
        link.symlink_to(after)
        assert policy._resolve_dangerous_roots((link,), {}) == (after,)


def test_index_rechecks_generation_after_lock(owner, monkeypatch, n):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError, read_bytes_beneath
    from agent_py_agent.agent.user_space import home_indexes as index

    path, row = owner / "index.jsonl", {"id": "item"}
    calls, stamp = [], index._index_file_stamp
    monkeypatch.setattr(index, "_index_file_stamp", lambda key: calls.append(key) or stamp(key))
    append = index._append_changed_index_record
    assert append(path, row, key_fields=("id",))
    calls.clear()
    for _ in range(n):
        assert not append(path, row, key_fields=("id",))
    assert len(calls) == n
    path.rename(owner / "old")
    path.touch()
    assert append(path, row, key_fields=("id",))
    assert path.read_bytes() == (owner / "old").read_bytes() != b""
    path.unlink()
    path.symlink_to(owner / "old")
    assert looks.step_real_path(path) == owner / "old"
    with pytest.raises(NoFollowPathError):
        read_bytes_beneath(owner, (path.name,))


def test_policy_stamps_and_fresh_authority(owner, monkeypatch, n):
    from agent_py_agent.agent.settings import capability_config as config

    path, yaml = owner / "permissions.json", owner / "capability_config.yaml"
    path.write_text('{"schema_version":"permissions.v1","network":{"enabled":true}}')
    yaml.write_text("background_user_action_notice_enabled: false")
    calls = _count_lookups(monkeypatch)
    read = owner_policy._read_permissions_snapshot_at
    parses, parse = [], config._load_capability_config
    monkeypatch.setattr(config, "_load_capability_config", lambda file: parses.append(file) or parse(file))
    with sqlite_wakeup():
        key = config._config_stat_key(yaml)
        for _ in range(n):
            assert config._config_stat_key(yaml) == key
            assert read(path, once_per_step=True).report.payload["network"]["enabled"]
        assert calls[str(yaml)] == 1 and calls[str(path)] <= 2
        first = config.load_capability_config(yaml)
        first.background_user_action_notice_enabled = True
        assert not config.load_capability_config(yaml).background_user_action_notice_enabled
        assert parses == [yaml]
        path.rename(owner / "old")
        path.symlink_to(owner / "old")
        assert read(path).report.load_error
        release_idle_scope_connections()
        assert read(path, once_per_step=True).report.load_error
        yaml.rename(owner / "prior")
        yaml.write_text("background_user_action_notice_enabled: true")
        assert config._config_stat_key(yaml) != key
        assert config.load_capability_config(yaml).background_user_action_notice_enabled
        yaml.unlink()
        yaml.symlink_to(owner / "prior")
        release_idle_scope_connections()
        with pytest.raises(ValueError, match="符号链接"):
            config.load_capability_config(yaml)


def test_builtins_shared_and_user_template_link_rejected(owner, monkeypatch, n):
    calls, paths = [], roles._builtin_template_paths
    monkeypatch.setattr(roles, "_builtin_template_paths", lambda: calls.append(1) or paths())
    for _ in range(n):
        assert roles.load_role_template_store().templates
    assert len(calls) <= 1
    with sqlite_wakeup():
        assert not roles.load_role_template_store(owner).issues
        (owner / "linked.json").symlink_to(paths()[0])
        release_idle_scope_connections()
        assert roles.load_role_template_store(owner).issues


def test_relinked_directory_same_leaf(owner):
    folder = owner / "roles"
    folder.mkdir()
    (folder / "entry.json").write_text("[]")
    path = owner / "permissions.json"
    path.write_text('{"schema_version":"permissions.v1","network":{"enabled":true}}')
    with sqlite_wakeup():
        assert not roles.load_role_template_store(folder).issues
        assert not owner_policy._read_permissions_snapshot_at(path).report.load_error
    for original in (folder, owner):
        original.symlink_to(original.rename(original.with_suffix(".saved")))
    with sqlite_wakeup():
        assert roles.load_role_template_store(folder).issues
        assert owner_policy._read_permissions_snapshot_at(path).report.load_error


@pytest.mark.skipif(sys.platform != "darwin", reason="仅 macOS 配备 Seatbelt")
def test_system_binary_probe_and_launch(owner, monkeypatch, n):
    from agent_py_agent.agent.attempt import sandbox

    calls, which = [], sandbox.shutil.which
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: calls.append(name) or which(name))
    monkeypatch.setattr(sandbox.AttemptExecutionSandbox, "_READINESS_CACHE", {})
    spec = sandbox.AttemptSandboxSpec(owner, owner, owner, owner)
    for _ in range(n):
        assert sandbox.AttemptExecutionSandbox(spec).probe(binary_only=True).ready
    assert calls == ["sandbox-exec"]
    monkeypatch.setenv("PATH", str(owner))
    with pytest.raises(sandbox.SandboxUnavailableError, match="SEATBELT_NOT_FOUND"):
        sandbox.AttemptExecutionSandbox(spec)._macos_argv(["true"])


def test_skill_roots_use_one_catalog(owner, monkeypatch, n):
    from agent_py_agent.agent.capability import skill_service as skills

    builtin = owner / "builtin"
    builtin.mkdir()
    home = SimpleNamespace(owner_home_dir=owner, shared_builtin_dir=builtin, shared_skills_dir=owner / "shared")
    enabled = SimpleNamespace(enabled_skill_sources=("owner", "workspace", "builtin"))
    service = skills.SkillsService(home_paths=home, workspace_root=owner, policy_provider=lambda: enabled)
    calls = _count_lookups(monkeypatch)
    with sqlite_wakeup():
        roots, missing = service._skill_roots_and_missing(owner, enabled)
        assert owner / "skills" in missing
        for _ in range(n):
            assert service._skill_roots(owner, enabled) == roots
        assert calls[str(builtin)] == 1
        builtin.rename(owner / "original")
        builtin.symlink_to(owner / "original")
        release_idle_scope_connections()
        public = service._skill_roots(owner, enabled)[-1]
        assert public.path == builtin
        assert "SKILL_PATH_ESCAPE" in {error.code for error in skills._discover_root(public)[1]}


def test_lock_folder_reused_but_creation_and_lock_verify_live(owner, n, monkeypatch):
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.common import nofollow_fs as fs

    folder = owner / "runs"
    target = folder / "lock"
    target.touch()
    calls = _count_lookups(monkeypatch)
    with sqlite_wakeup(), target.open("rb") as held:
        info = looks.entry(folder)
        for _ in range(n):
            assert json_io._path_lock_key(target)[:2] == (info.st_dev, info.st_ino)
        assert calls[str(folder)] == 1
        for _ in range(n):
            assert fs.split_existing_anchor(folder / "new", resolve_parent=True) == (folder, ("new",))
        assert calls[str(folder)] == n + 1
        folder.rename(owner / "saved")
        folder.symlink_to(owner / "absent")
        assert not json_io._descriptor_matches_lock_path(held.fileno(), target)
        with pytest.raises(fs.NoFollowPathError):
            fs.ensure_private_dir(folder / "new")
        assert not (owner / "absent").exists()


def test_existing_workspace_uses_current_directory_proof(owner, n, monkeypatch):
    folder = owner / "workspace"
    folder.mkdir()
    calls, original = [], type(folder).is_dir
    monkeypatch.setattr(type(folder), "is_dir", lambda path: calls.append(path) or original(path))
    with sqlite_wakeup():
        for _ in range(n):
            assert workspace.validate_workspace_directory(folder, owner_home=owner, is_admin=False) == folder
        if hasattr(os, "O_NOFOLLOW_ANY"):
            assert folder not in calls
        folder.rename(owner / "prior")
        folder.symlink_to(owner.parent)
        with pytest.raises(workspace.WorkspaceDirectoryError):
            workspace.validate_workspace_directory(folder, owner_home=owner, is_admin=False)
