"""按真实文件调用计数，另用 PTY 准入和原生 Seatbelt 核对 Full Access 保护。"""
import json
import os
import subprocess
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.attempt import sandbox
from agent_py_agent.agent.capability import agents_source_processes as sources
from agent_py_agent.agent.capability.agents_source_contract import AgentsContractError
from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.tooling import pty_sessions as pty
from agent_py_agent.agent.tooling.sandbox import SandboxSpec, build_bwrap_argv
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.managed_user_governance import ManagedUserGovernanceService
from agent_py_agent.tests.test_agents_source_repository import choose
from agent_py_agent.tests.test_persona_write_scan_o1 import _count, _home_fixture
from agent_py_agent.tests.test_sandbox_profile_perf import _spec
from agent_py_agent.tests.test_sandbox_profile_perf import native_seatbelt as native_seatbelt


def _measure(root, size):
    main = root / "owners/local/main"
    users = root / "owners/providers/feishu/users"
    for directory in (main.parent / "users", users, users.parent / "groups"):
        directory.mkdir(parents=True)
    for home in [main, *(users / f"person{i:05}" for i in range(size - 1))]:
        (home / "persona").mkdir(parents=True)
        for name in ("SOUL.md", "USER.md", "AGENTS.md"):
            (home / name).write_text("synthetic\n")
    spec = _spec(root, main, compact=True)
    sample = {}
    for name, call in (
        ("config", lambda: sources.process_source_configurations(main, full_access=True)),
        ("snapshot", lambda: policy.persona_process_protection_snapshot(main, all_owners=True)),
        ("profile", lambda: sandbox.build_macos_sandbox_profile(spec)),
    ):
        previous = call()
        current, sample[name] = _count(call)
        assert previous == current
    return sample


def test_hot_process_file_calls_are_independent_of_owner_count(tmp_path, monkeypatch):
    # 布局刚写完时，粗时钟系统（Linux）上目录时间仍在采集的同一刻度内，首读要做同刻度复核。
    # 这里把策略时钟拨过两拍，只量热读；同刻度复核本身由 test_persona_process_coarse_clock 覆盖。
    monkeypatch.setattr(policy, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + 2 * policy._PERSONA_TICK_NS))
    samples = {size: _measure(tmp_path / f"n{size}" / "store", size) for size in (1, 100, 2000)}
    assert samples[1] == samples[100] == samples[2000], json.dumps(samples)


@pytest.fixture
def layout(tmp_path):
    root = (tmp_path / "store").resolve()
    main, peer = _home_fixture(root, 3)
    return root, main, peer


def _select(root, home, path):
    path.write_text("synthetic instructions\n")
    repo = AgentsSourceRepository(owner=home.relative_to(root / "owners").as_posix(), owner_home=home,
                                  path_policy=policy.PathAccessPolicy.from_values(mode="full", agent_home_root=root))
    return choose(repo, path)


@pytest.mark.parametrize("change", ["external", "first", "lock", "default-lock"])
def test_pty_rejects_source_changes_during_preparation(layout, monkeypatch, change):
    root, main, peer = layout
    if change == "external":
        _select(root, peer, root.parent / "outside.md")
    if change == "lock":
        _select(root, peer, peer / "inside.md")
    before = sources.process_source_configurations(main, full_access=True)
    registry = pty.PtySessionRegistry()

    def prepare(*args, **kwargs):
        if change in {"external", "first"}:
            _select(root, peer, peer / "new.md")
        else:
            owner = peer.relative_to(root / "owners").as_posix()
            ManagedUserGovernanceService(root).set_persona(owner, persona_mode="admin_locked", expected_revision=0)
        return ["/usr/bin/true"], False

    monkeypatch.setattr(pty, "_sandbox_exec", prepare)
    try:
        with pytest.raises(AgentsContractError, match="AGENTS_SOURCE_IDENTITY_CHANGED"):
            registry.start("true", main, host_policy=pty.PtyHostPolicy(protected_persona_root=main))
        assert not sources.process_source_configurations_current(before, owner_home=main, full_access=True)
        after = dict(sources.process_source_configurations(main, full_access=True))
        assert peer.with_name("person00000").as_posix() not in after
        if change != "default-lock":
            assert after[str(peer)][-1] == {"external": 2, "first": 1, "lock": 0}[change]
    finally:
        registry.clear()


def test_local_governance_and_account_publish_invalidate_default_source(layout):
    root, main, _ = layout
    store = LocalUserStore(root)
    LocalUserLifecycle(store).create("alice", idempotency_key="persona-process-account")
    before = sources.process_source_configurations(main, full_access=True)
    ManagedUserGovernanceService(root).set_persona("local/alice", persona_mode="admin_locked", expected_revision=0)
    assert not sources.process_source_configurations_current(before, owner_home=main, full_access=True)
    locked = sources.process_source_configurations(main, full_access=True)
    store.save("alice", store.read_record("alice"))
    assert not sources.process_source_configurations_current(locked, owner_home=main, full_access=True)


def test_scoped_feishu_keeps_own_cas_and_ignores_other_owner_changes(layout):
    root, main, peer = layout
    before = sources.process_source_configurations(peer)
    assert len(before) == 1 and before[0][0] == str(peer) and before[0][1][-1] == 0
    _select(root, main, root.parent / "outside.md")
    assert sources.process_source_configurations_current(before, owner_home=peer)
    target = peer / "guide.md"
    _select(root, peer, target)
    assert not sources.process_source_configurations_current(before, owner_home=peer)
    paths = policy.persona_process_protected_paths(peer)
    assert target in paths and root.parent / "outside.md" not in paths


def test_full_snapshot_is_sparse_and_linux_hides_peer_sources(layout):
    from agent_py_agent.tests.test_agents_source_mount_order import view

    root, main, peer = layout
    other = peer.with_name("person00000")
    custom = other / "workspace.rules"
    _select(root, other, custom)
    paths = policy.persona_process_protected_paths(main, all_owners=True)
    assert custom in paths and main / "SOUL.md" in paths and peer / "SOUL.md" not in paths
    protected = {item.path for item in policy.persona_mount_protection_snapshot(main, all_owners=True)}
    argv = build_bwrap_argv(SandboxSpec(main, main, full_access=True, bwrap_path="/fake/bwrap"))
    for target in (custom, *(peer / name for name in ("SOUL.md", "USER.md", "AGENTS.md", "persona"))):
        assert target in protected
        assert view(argv, target) == ("--tmpfs", None, root / "owners")
        assert str(target) not in argv
    assert view(argv, main / "SOUL.md")[0] == "--ro-bind"


@pytest.mark.parametrize("mode", ["plain", "compact", "foreground"])
def test_full_profile_protects_other_owners_in_seatbelt(layout, native_seatbelt, mode):
    root, main, peer = layout
    outside = root.parent / "outside.md"
    inside = peer.with_name("person00001") / "team.rules"
    _select(root, peer.with_name("person00000"), outside)
    _select(root, inside.parent, inside)
    spec = sandbox.AttemptSandboxSpec(main, main, main, main, full_access=True)
    if mode == "compact":
        spec = _spec(root, main, compact=True)
    elif mode == "foreground":
        spec = replace(spec, foreground_admin_full_access=True)
    profile = sandbox.build_macos_sandbox_profile(spec)
    assert str(inside) in profile and str(outside) in profile

    def write(target):
        return subprocess.run([native_seatbelt, "-p", profile, "/bin/sh", "-c", 'printf changed > "$1"',
                               "check", str(target)], capture_output=True, timeout=10)

    allowed = peer / "workspace/result.txt"
    assert write(allowed).returncode == 0 and allowed.read_bytes() == b"changed"
    for path in (peer / "SOUL.md", peer / "persona/new.txt", outside, inside):
        before = path.read_bytes() if path.exists() else None
        assert write(path).returncode != 0
        assert (path.read_bytes() if path.exists() else None) == before
    moved = peer.with_name("moved")
    assert subprocess.run([native_seatbelt, "-p", profile, "/bin/mv", str(peer), str(moved)],
                          capture_output=True, timeout=10).returncode != 0
    assert peer.is_dir() and not moved.exists()


def test_profile_rechecks_layout_after_render_and_rejects_linked_nodes(layout, monkeypatch):
    root, main, peer = layout
    spec = _spec(root, main, compact=True)
    render = sandbox._cached_macos_profile

    def publish(key, rules):
        result = render(key, rules)
        peer.with_name("another").mkdir()
        return result

    with monkeypatch.context() as changes:
        changes.setattr(sandbox, "_cached_macos_profile", publish)
        with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
            sandbox.build_macos_sandbox_profile(spec)
    os.link(peer / "USER.md", root.parent / "linked")
    with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        sandbox.build_macos_sandbox_profile(spec)


def test_compact_host_alias_and_source_identity_survive_cache_hit(layout):
    root, main, peer = layout
    alias = root.parent / "actual-config"
    alias.mkdir()
    (peer / "config").symlink_to(alias, target_is_directory=True)
    spec = _spec(root, main, compact=True)
    first = sandbox.build_macos_sandbox_profile(spec)
    assert str(alias) in first
    assert sandbox.build_macos_sandbox_profile(spec) is first
    target = peer / "guide.md"
    _select(root, peer, target)
    assert str(target) in sandbox.build_macos_sandbox_profile(spec)
    target.rename(peer / "old")
    target.write_text("replacement")
    with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        sandbox.build_macos_sandbox_profile(spec)
