"""只固定布局目录的 mtime 和 ctime，目录项、文件身份和全权裁决均使用真实文件系统。"""
import os
import time

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.attempt import sandbox
from agent_py_agent.agent.capability.agents_source_processes import process_source_configurations
from agent_py_agent.tests.test_persona_write_scan_o1 import _home_fixture
from agent_py_agent.tests.test_sandbox_profile_perf import _spec


@pytest.fixture
def same_tick(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "store"
    stable = root / "owners/providers/other/users/stable"
    stable.mkdir(parents=True)
    (stable / "AGENTS.md").touch()
    main, peer = _home_fixture(root, 2000)
    outside = root.parent / "outside"
    outside.mkdir()
    spec = _spec(root, main, compact=True)
    container = peer.parent.stat()
    unrelated = (stable / "AGENTS.md").stat()
    observed = []
    tick = None

    def coarse(original):
        def read(path, *args, **kwargs):
            nonlocal tick
            info = original(path, *args, **kwargs)
            if os.path.samestat(info, unrelated):
                observed.append(path)
            if not os.path.samestat(info, container):
                return info
            # 在首次读印记的那一刻取值。后续读即使跨过多个刻度，也必须看见同一个时间。
            if tick is None:
                tick = time.time_ns()
            return os.stat_result(info, {"st_mtime_ns": tick, "st_ctime_ns": tick,
                                         "st_mtime": tick / 1e9, "st_ctime": tick / 1e9})
        return read

    monkeypatch.setattr(os, "stat", coarse(os.stat))
    monkeypatch.setattr(os, "lstat", coarse(os.lstat))
    return main, peer, outside, spec, observed


def test_same_tick_removed_owner_symlink_recovers(same_tick):
    main, peer, outside, spec, observed = same_tick
    link = peer.with_name("linked")
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(policy.AgentsSourceProtectionError, match="owner symlink"):
        process_source_configurations(main, full_access=True)
    assert observed
    observed.clear()
    before = policy._persona_dir_stamp(peer.parent)
    link.unlink()
    assert policy._persona_dir_stamp(peer.parent) == before
    assert sandbox.build_macos_sandbox_profile(spec)
    assert not observed


def test_same_tick_new_external_owner_symlink_is_rejected(same_tick):
    main, peer, outside, spec, observed = same_tick
    assert process_source_configurations(main, full_access=True)
    assert observed
    observed.clear()
    before = policy._persona_dir_stamp(peer.parent)
    peer.with_name("linked").symlink_to(outside, target_is_directory=True)
    assert policy._persona_dir_stamp(peer.parent) == before
    with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        sandbox.build_macos_sandbox_profile(spec)
    assert not observed


def test_same_tick_layout_change_rechecks_persona_hardlinks(same_tick):
    main, peer, outside, spec, observed = same_tick
    assert process_source_configurations(main, full_access=True)
    assert observed
    observed.clear()
    before = policy._persona_dir_stamp(peer.parent)
    os.link(peer / "AGENTS.md", outside / "copy")
    peer.with_name("another").mkdir()
    assert policy._persona_dir_stamp(peer.parent) == before
    with pytest.raises(sandbox.SandboxUnavailableError, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        sandbox.build_macos_sandbox_profile(spec)
    assert not observed
