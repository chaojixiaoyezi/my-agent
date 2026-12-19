"""Full Access人格写门只看相关owner之后的保护矩阵（owner 12-18「不要有O(N)那些」）：经产品路径给别的owner配置的外部来源、
数据卷别名、坏配置自愈、跨owner硬链接、指向外部的人格符号链接、布局上层与符号链接owner目录。管理员（TUI, local/main
Full Access）与飞书owner（单owner策略）各看一遍；全部是合成数据。"""
import os
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.tests.test_agents_source_repository import choose
from agent_py_agent.tests.test_persona_write_scan_o1 import _home_fixture

TOOL = 'PERSONA_WRITE_REQUIRES_TOOL'
INVALID = 'PATH_AGENTS_SOURCE_PROTECTION_INVALID'


def _code(policy, path):
    decision = policy.check_write(path)
    return '' if decision.allowed else decision.code


@pytest.fixture
def store(tmp_path):
    root = (tmp_path / 'store').resolve()
    main, peer = _home_fixture(root, 3)
    admin = PathAccessPolicy.from_values(mode='full', agent_home_root=root)
    feishu = PathAccessPolicy.from_values(mode='full', agent_home_root=root, owner_scope_root=peer)
    return root, main, peer, admin, feishu


def test_other_owner_external_source_set_through_repository_after_first_write_is_protected(store, tmp_path):
    root, main, peer, admin, feishu = store
    source = (tmp_path / 'outside/notes/handbook.md').resolve()
    source.parent.mkdir(parents=True)
    source.write_bytes(b'Ordinary project notes\n')
    assert _code(admin, source) == '' and _code(admin, main / 'workspace/new.txt') == ''
    repo = AgentsSourceRepository(owner=peer.relative_to(root / 'owners').as_posix(), owner_home=peer, path_policy=admin)
    choose(repo, source)
    assert _code(admin, source) == TOOL
    assert _code(admin, source.parent) == TOOL
    assert _code(admin, source.parent / 'status.txt') == ''
    assert _code(admin, main / 'workspace/new.txt') == ''
    assert _code(feishu, peer / 'workspace/new.txt') == ''
    assert _code(feishu, peer / 'SOUL.md') == _code(admin, peer / 'SOUL.md') == TOOL


@pytest.mark.skipif(sys.platform != 'darwin', reason='the /System/Volumes/Data firmlink exists only on macOS')
def test_data_volume_alias_of_the_store_is_mapped_back(store):
    root, main, peer, admin, feishu = store
    alias = Path('/System/Volumes/Data' + str(root))
    assert os.path.samestat(alias.stat(), root.stat())
    other = alias / peer.relative_to(root)
    assert _code(admin, other / 'SOUL.md') == TOOL
    assert _code(admin, other / 'persona/new.txt') == TOOL
    assert _code(admin, other / 'workspace/new.txt') == ''
    assert _code(admin, alias / main.relative_to(root) / 'workspace/new.txt') == ''
    assert _code(feishu, peer / 'persona/new.txt') == TOOL


def test_other_owner_bad_config_denies_until_repaired_by_hand(store):
    root, main, peer, admin, feishu = store
    config = peer / 'persona/agents_source.json'
    config.write_bytes(b'broken JSON')
    assert _code(admin, main / 'workspace/new.txt') == INVALID
    assert _code(feishu, peer / 'workspace/new.txt') == INVALID
    config.unlink()
    assert _code(admin, main / 'workspace/new.txt') == ''
    assert _code(feishu, peer / 'workspace/new.txt') == ''


def test_hard_links_to_persona_nodes_keep_the_owner_guard(store, tmp_path):
    root, main, peer, admin, feishu = store
    outside = tmp_path / 'outside'
    outside.mkdir()
    other = root / 'owners/providers/feishu/users/person00000'
    os.link(other / 'SOUL.md', outside / 'copy-of-soul.md')
    os.link(main / 'SOUL.md', main / 'workspace/main-soul.md')
    os.link(peer / 'USER.md', peer / 'workspace/user-link.md')
    os.link(main / 'workspace/existing.txt', outside / 'linked-business.txt')
    assert _code(admin, outside / 'copy-of-soul.md') == TOOL
    assert _code(admin, main / 'workspace/main-soul.md') == TOOL
    assert _code(admin, peer / 'workspace/user-link.md') == _code(feishu, peer / 'workspace/user-link.md') == TOOL
    assert _code(admin, outside / 'linked-business.txt') == ''


def test_other_owner_symlinked_persona_node_protects_its_target(store, tmp_path):
    root, main, peer, admin, feishu = store
    body = (tmp_path / 'outside/soul-body.md').resolve()
    body.parent.mkdir(parents=True)
    body.write_bytes(b'Synthetic persona\n')
    other = root / 'owners/providers/feishu/users/person00000'
    (other / 'SOUL.md').unlink()
    (other / 'SOUL.md').symlink_to(body)
    assert _code(admin, body) == TOOL
    assert _code(admin, body.parent / 'other.txt') == ''
    assert _code(feishu, peer / 'workspace/new.txt') == ''


def test_layout_containers_follow_the_owners_below_them(store):
    root, main, peer, admin, feishu = store
    assert _code(admin, peer.parent) == TOOL
    assert _code(admin, root / 'owners/providers/feishu') == TOOL
    assert _code(admin, root / 'owners/providers') == TOOL
    assert _code(admin, root / 'owners') == TOOL
    assert _code(admin, root / 'owners/local/users') == ''
    assert _code(admin, root / 'owners/providers/feishu/groups') == ''
    assert _code(admin, root / 'owners/providers/feishu/users/.staging') == ''


def test_symlinked_owner_directory_denies_until_removed(store, tmp_path):
    root, main, peer, admin, feishu = store
    elsewhere = tmp_path / 'elsewhere-home'
    elsewhere.mkdir()
    link = peer.parent / 'person99999'
    link.symlink_to(elsewhere, target_is_directory=True)
    assert _code(admin, main / 'workspace/new.txt') == INVALID
    assert _code(feishu, peer / 'workspace/new.txt') == ''
    link.unlink()
    assert _code(admin, main / 'workspace/new.txt') == ''
