"""单独统计全权准备中可以由共同上层证明不存在的路径，保留真实的治理和别名。"""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.capability import agents_source_processes as sources
from agent_py_agent.agent.user_space.managed_user_governance import (
    ManagedUserGovernanceService,
    provider_owner_governance,
)
from agent_py_agent.tests.test_persona_write_scan_o1 import _home_fixture


@pytest.fixture(scope="module")
def inventory(tmp_path_factory):
    root = tmp_path_factory.mktemp("dependencies").resolve() / "store"
    _, peer = _home_fixture(root, 2000)
    group = peer.parent.parent / "groups" / "team"
    group.mkdir(parents=True)
    ManagedUserGovernanceService(root).set_persona(
        peer.relative_to(root / "owners").as_posix(), persona_mode="admin_locked", expected_revision=0,
    )
    readonly = peer.with_name("person01001")
    hidden = peer.with_name("person01002")
    crowded = peer.with_name("person01003")
    for name in ("config-target", "services-target", "data-target"):
        (root.parent / name).mkdir()
    (readonly / "config").symlink_to(root.parent / "config-target", target_is_directory=True)
    (hidden / "workspace/runtime").mkdir(parents=True)
    (hidden / "workspace/runtime/services").symlink_to(root.parent / "services-target", target_is_directory=True)
    for index in range(100):
        (crowded / f"item{index}").touch()
    (crowded / "data").symlink_to(root.parent / "data-target", target_is_directory=True)
    return root, policy._process_owner_memo(root), peer, group, (readonly, hidden, crowded)


def test_default_governance_probes_only_existing_provider_subjects(inventory):
    _, layout, peer, group, _ = inventory
    watched = tuple(provider_owner_governance(home)[2].parents[1] for home in (peer, group))
    probes = set()
    original = os.lstat

    def observe(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path).parent.parent in watched:
            probes.add(Path(path))
        return original(path, *args, **kwargs)

    with patch.object(os, "lstat", observe):
        sources._validate_default_governance(layout)
    assert probes == {provider_owner_governance(peer)[2]}, len(probes)


def test_host_alias_probe_skips_absent_branches_but_preserves_nested_links(inventory):
    root, layout, peer, _, aliases = inventory
    original = os.lstat
    missing_probes = set()

    def observe(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path).name == "sessions" and Path(path).parent.parent == peer.parent:
            missing_probes.add(Path(path).parent)
        return original(path, *args, **kwargs)

    with patch.object(os, "lstat", observe):
        homes = layout.macos_alias_homes
    assert set(homes) == set(aliases)
    readonly, hidden = policy.macos_host_alias_paths(homes)
    assert root.parent / "config-target" in readonly
    assert root.parent / "data-target" in readonly
    assert root.parent / "services-target" in hidden
    # 有大量业务文件的目录可按固定声明逐项查，稀疏目录不探测缺失的分支。
    assert missing_probes <= {aliases[-1]}, len(missing_probes)
