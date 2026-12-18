"""W3 维护夹具把空目录当成什么物理户；只解析位置和查库存，不创建会话、见证、分片或清理记录。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.compact_pack import thread_packs_present
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_issues_w3_compact_reachability import (
    _reachability_case_root,
    home_for,
)


def test_w3_maintenance_fixture_points_to_the_physical_owner_without_writes(tmp_path):
    case = SimpleNamespace(root=_reachability_case_root(tmp_path))
    home = home_for(case)
    assert not thread_packs_present(home.owner_home_dir, "synthetic-thread")
    assert home.owner_home_dir == resolve_owner_home(tmp_path, OwnerIdentity.local_user("fixture")).home_dir
    assert home.owner_compact_dir == home.owner_home_dir / "compact"
    assert list(tmp_path.iterdir()) == []


def test_a_bare_root_still_cannot_be_used_as_a_pack_identity(tmp_path):
    with pytest.raises(OSError, match="compact pack owner home is not canonical"):
        thread_packs_present(tmp_path, "synthetic-thread")
    assert list(tmp_path.iterdir()) == []


def test_an_empty_feishu_owner_query_does_not_activate_storage(tmp_path):
    owner = resolve_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", "fixture"))
    assert not thread_packs_present(owner.home_dir, "synthetic-thread")
    assert list(tmp_path.iterdir()) == []
