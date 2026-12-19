"""多数据根轮流启动、治理拒绝和提交后部分失败均使用合成目录及真实仓库。"""
import os

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.capability import agents_source_processes as sources
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.user_space.managed_user_governance import (
    ManagedUserGovernanceService,
    _GovernanceControl,
    provider_owner_governance,
)
from agent_py_agent.tests.test_persona_write_scan_o1 import _count, _home_fixture
from agent_py_agent.tests.test_sandbox_profile_perf import _spec


def test_alternating_roots_do_not_revisit_all_default_authorities(tmp_path):
    roots = [tmp_path / f"store{i}" for i in (1, 100, 2000)]
    homes = [_home_fixture(root, size)[0] for root, size in zip(roots, (1, 100, 2000))]

    def snapshot(home):
        return sources.process_source_configurations(home, full_access=True)

    frozen = [snapshot(home) for home in homes]
    counts = []
    for main, original in zip(homes, frozen):
        current, sample = _count(snapshot, main)
        assert current == original
        counts.append(sample)
    assert counts[0] == counts[1] == counts[2], counts


def test_bad_provider_authority_rejects_even_without_a_source_and_recovers(tmp_path):
    root = tmp_path / "store"
    main, peer = _home_fixture(root, 2)
    _, _, authority = provider_owner_governance(peer)
    authority.parent.mkdir(parents=True)
    authority.write_bytes(b"broken")
    with pytest.raises(HostAPIError, match="STORE_UNAVAILABLE"):
        sources.process_source_configurations(main, full_access=True)
    authority.unlink()
    assert dict(sources.process_source_configurations(main, full_access=True))[str(main)][-1] == 0


def test_governance_commit_invalidates_before_mirror_failure(tmp_path):
    root = tmp_path / "store"
    main, peer = _home_fixture(root, 2)
    _, identity, _ = provider_owner_governance(peer)
    control = _GovernanceControl(root, provider_owner=identity)
    frozen = sources.process_source_configurations(main, full_access=True)
    (peer / "config").write_bytes(b"not a directory")
    with pytest.raises(HostAPIError, match="GOVERNANCE_MIRROR_FAILED"):
        control.commit_policy({"persona_mode": "admin_locked"}, 0, "local/main")
    assert control.policy()["persona_mode"] == "admin_locked"
    assert not sources.process_source_configurations_current(frozen, owner_home=main, full_access=True)


def test_profile_cache_key_tracks_real_writes_and_layout_recovery(tmp_path):
    from agent_py_agent.agent.attempt import sandbox

    root = tmp_path / "store"
    main, peer = _home_fixture(root, 1)
    spec = _spec(root, main, compact=True)
    first = sandbox.build_macos_sandbox_profile(spec)
    assert first is sandbox.build_macos_sandbox_profile(spec)
    owner = peer.relative_to(root / "owners").as_posix()
    ManagedUserGovernanceService(root).set_persona(owner, persona_mode="admin_locked", expected_revision=0)
    assert sandbox.build_macos_sandbox_profile(spec) is not first
    link = peer.with_name("linked")
    link.symlink_to(peer, target_is_directory=True)
    with pytest.raises(policy.AgentsSourceProtectionError, match="owner symlink"):
        sources.process_source_configurations(main, full_access=True)
    with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        sandbox.build_macos_sandbox_profile(spec)
    link.unlink()
    assert sandbox.build_macos_sandbox_profile(spec)
    os.link(peer / "AGENTS.md", tmp_path / "copy")
    peer.with_name("next").mkdir()
    with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        sandbox.build_macos_sandbox_profile(spec)
