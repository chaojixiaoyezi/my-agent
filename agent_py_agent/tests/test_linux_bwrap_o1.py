"""核对 Linux 挂载开销和真实源校验，构造 argv 不需要 Linux 或 Docker。"""
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import path_access_policy
from agent_py_agent.agent.attempt.sandbox import AttemptExecutionSandbox, SandboxHostPolicy
from agent_py_agent.agent.path_access_policy import persona_process_projection
from agent_py_agent.agent.tooling import sandbox, shell
from agent_py_agent.agent.tooling.sandbox import (
    ResourceLimits,
    SandboxSpec,
    SandboxUnavailable,
    build_bwrap_argv,
)
from agent_py_agent.tests.test_agents_source_mount_order import view
from agent_py_agent.tests.test_agents_source_protection import protected as protected
from agent_py_agent.tests.test_persona_write_scan_o1 import _count


def _layout(root, size, provider):
    local = root / "owners/local/main"
    users = root / "owners/providers/feishu/users"
    for path in (local.parent / "users", users, users.parent / "groups"):
        path.mkdir(parents=True)
    own = users / "current" if provider else local
    for home in [own, *(users / f"peer{i:05d}" for i in range(size - 1))]:
        (home / "persona").mkdir(parents=True)
        (home / "data/private_interactions").mkdir(parents=True)
        for name in ("SOUL.md", "USER.md", "AGENTS.md"):
            (home / name).write_bytes(b"synthetic\n")
    (own / "workspace").mkdir()
    return own


@pytest.fixture
def linux_argv(monkeypatch):
    # 本机只跳过二进制探测和平台选择。完整的 Shell 策略、Attempt 转换与挂载编译都运行。
    monkeypatch.setattr(shell, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(AttemptExecutionSandbox, "build_argv", AttemptExecutionSandbox._linux_argv)
    monkeypatch.setattr(sandbox, "find_bwrap", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "_PROC_MOUNT_KIND", "dir")
    monkeypatch.setattr(sandbox, "find_sandbox_helper", lambda: None)


def _shell_argv(home, mode="read_only"):
    argv, use_shell = shell._sandbox_exec(
        "true", home / "workspace", None, home,
        host_policy=SandboxHostPolicy(full_access_other_owner_homes=mode),
    )
    assert not use_shell
    return argv


@pytest.mark.parametrize("provider", [False, True])
def test_bwrap_owner_count(tmp_path, provider, linux_argv, monkeypatch):
    isolate = sandbox._isolate_other_owners
    validate = sandbox.validate_persona_configuration
    checked, projections = [], []

    def record_check(item):
        validate(item)
        if item.configuration is not None:
            checked.append(item.path.parent)

    def record_projection(*args):
        _, calls = _count(isolate, *args)
        projections.append(calls)

    monkeypatch.setattr(sandbox, "validate_persona_configuration", record_check)
    monkeypatch.setattr(sandbox, "_isolate_other_owners", record_projection)
    offset_ns = 0
    monkeypatch.setattr(
        path_access_policy,
        "time",
        SimpleNamespace(time_ns=lambda: time.time_ns() + offset_ns),
    )

    scans = {"shell": {}, "full": {}}
    samples = {}
    for size in (1, 100, 1140, 11400):
        root = (tmp_path / f"n{size}" / "store").resolve()
        home = _layout(root, size, provider)
        homes = {home, *(root / "owners/providers/feishu/users").iterdir()}
        assert len(homes) == size
        offset_ns += 2 * path_access_policy._PERSONA_TICK_NS
        # 预建原有布局清单。每次全权构造仍须逐户复核，最后的视图收窄不能再访问文件系统。
        persona_process_projection(home, all_owners=True)

        def measure(kind, fn, arg):
            checked.clear()
            projections.clear()
            argv, calls = _count(fn, arg)
            if kind == "scoped":
                assert checked == [home] and not projections
                return len(argv), calls
            assert len(checked) == size and set(checked) == homes
            assert projections == [(0, 0, 0, 0, 0)]
            scans[kind][size] = calls
            return len(argv), calls[2:], projections[0]

        cases = {"shell": measure("shell", _shell_argv, home)}
        for full in (False, True):
            # 全权沿用 controlled_exec 的整棵 owners 只读、本人恢复写；受限沿用任务写根。
            spec = SandboxSpec(
                home, home / "workspace", protected_persona_root=home, bwrap_path="/usr/bin/bwrap",
                write_roots=(home,) if full else (home / "workspace",),
                write_scope_denied_roots=(root / "owners",) if full else (), full_access=full,
                resource_limits=ResourceLimits(nice_increment=0, oom_score_adj=0),
            )
            kind = "full" if full else "scoped"
            cases[kind] = measure(kind, build_bwrap_argv, spec)
        samples[size] = cases
    assert samples[1] == samples[100] == samples[1140] == samples[11400], json.dumps(samples)
    for scan in scans.values():
        # 全链路 open、scandir、listdir 已逐档比对。stat 逐户增加，首次出现兄弟目录还有共享祖先的 lstat。
        for field in (0, 1):
            a, b, c, d = (scan[n][field] for n in (1, 100, 1140, 11400))
            assert a < b < c < d, json.dumps(scans)
            assert (c - b) * (11400 - 1140) == (d - c) * (1140 - 100), json.dumps(scans)
            if field == 1:
                assert (b - a) * (1140 - 100) == (c - b) * (100 - 1), json.dumps(scans)


def test_other_owner_names_are_not_looked_up_over_and_over(tmp_path, linux_argv):
    """每条全权命令都要过一遍所有用户：别人家的保护名称大多不存在，看一次就够，上级目录整次只解析一次。"""
    calls = {}
    for size in (20, 60):
        home = _layout((tmp_path / f"n{size}" / "store").resolve(), size, False)
        persona_process_projection(home, all_owners=True)
        _, calls[size] = _count(_shell_argv, home)
    names = len(path_access_policy.HOST_CONFIG_OWNER_PARTS) + len(path_access_policy._owner_state_parts())
    per_owner = [(more - less) / 40 for less, more in zip(calls[20], calls[60], strict=True)]
    assert sum(per_owner) < 4 * names, per_owner


@pytest.mark.parametrize("mode", ["read_only", "isolate"])
def test_other_owner_name_linked_elsewhere_keeps_its_target_read_only(tmp_path, linux_argv, mode):
    """别人家整个目录收紧后，家里的保护名称不再逐个挂；但指到目录之外或指进本人家里的链接，目标仍须只读。"""
    root = (tmp_path / "store").resolve()
    home = _layout(root, 3, False)
    first, second = (root / f"owners/providers/feishu/users/peer0000{i}" for i in range(2))
    shared, own, other = root / "shared/linked", home / "workspace/linked", second / "linked"
    for peer, name, target in ((first, "config", shared), (first, "capability_requests", own), (second, "config", other)):
        target.mkdir(parents=True)
        (peer / name).symlink_to(target, target_is_directory=True)
    argv = _shell_argv(home, mode)
    assert view(argv, shared / "file")[0] == view(argv, own / "file")[0] == "--ro-bind"
    assert view(argv, home / "workspace/out")[0] == view(argv, root / "shared/out")[0] == "--bind"
    assert view(argv, other / "file")[1] is None or view(argv, other / "file")[0] == "--ro-bind"
    assert not any(arg.startswith((str(first), str(second))) for arg in argv)


@pytest.mark.parametrize("provider", [False, True])
@pytest.mark.parametrize("mode", ["read_only", "isolate"])
def test_full_shell_isolates_other_homes_and_preserves_host_rules(tmp_path, linux_argv, provider, mode):
    root = (tmp_path / "store").resolve()
    home = _layout(root, 100, provider)
    peer = root / "owners/providers/feishu/users/peer00000"
    for path in (root / "config", home / "config", peer / "workspace"):
        path.mkdir()
    argv = _shell_argv(home, mode)
    for private in (peer / "workspace/file", peer / "data/private_interactions/file",
                    home / "data/private_interactions/file", root / "config/desktop.yaml"):
        assert view(argv, private)[1] is None
    for protected_path in (home / "SOUL.md", home / "config/file", home / "data/state"):
        assert view(argv, protected_path)[0] == "--ro-bind"
    for output in (home / "workspace/out", root / "shared/skills/out", root / "outside"):
        assert view(argv, output)[0] == "--bind"
    assert not any(arg.startswith(str(peer)) for arg in argv)

    # 旧规则会解析容器里的辅助目录链接。即便链接本身已被遮住，其落在本人家内的目标也不能放宽。
    target = home / "workspace/linked"
    target.mkdir()
    link = (home.parent.parent if provider else root / "owners") / ".auxiliary"
    link.symlink_to(target, target_is_directory=True)
    linked = _shell_argv(home, mode)
    assert view(linked, target / "file")[0] == ("--tmpfs" if mode == "isolate" else "--ro-bind")
    assert view(linked, home / "workspace/out")[0] == "--bind"


def test_full_owner_view_keeps_original_write_scope_and_source(protected):
    p = protected
    owners = p.root / "owners"
    peer = owners / "providers/feishu/users/peer"
    peer.mkdir(parents=True)
    spec = SandboxSpec(
        p.home, p.source.parent, bwrap_path="/usr/bin/bwrap", full_access=True,
        write_scope_denied_roots=(owners,), write_roots=(p.source.parent, peer),
    )
    argv = build_bwrap_argv(spec)
    assert view(argv, p.home / "plain")[0] == "--ro-bind"
    assert view(argv, p.source)[0] == "--ro-bind"
    assert view(argv, p.source.parent / "output")[0] == "--bind"
    assert view(argv, peer / "plain")[1] is None
    for limited in (replace(spec, read_only_paths=(owners,)), replace(spec, hidden_paths=(owners,))):
        protected_mount = view(build_bwrap_argv(limited), p.source.parent / "output")
        assert protected_mount[0] == ("--tmpfs" if limited.hidden_paths else "--ro-bind")


@pytest.mark.parametrize("change", ["hardlink", "config"])
def test_invalid_peer_authority_cannot_become_a_write_grant(tmp_path, change):
    root = (tmp_path / "store").resolve()
    home = _layout(root, 100, False)
    other = root / "owners/providers/feishu/users/peer00000"
    spec = SandboxSpec(home, home / "workspace", bwrap_path="/usr/bin/bwrap", full_access=True)
    original = build_bwrap_argv(spec)
    if change == "hardlink":
        changed = home / "workspace/duplicate"
        changed.hardlink_to(other / "USER.md")
    else:
        changed = other / "persona/agents_source.json"
        changed.write_bytes(b"{")
    with pytest.raises(SandboxUnavailable, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        build_bwrap_argv(spec)
    changed.unlink()
    assert build_bwrap_argv(spec) == original
