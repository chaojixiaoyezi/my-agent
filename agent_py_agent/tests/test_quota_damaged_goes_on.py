"""断电后配额文件可能是空的或半截：坏文件另存、换成默认配额，这个人的定时轮次照常；能读懂的设置不动。"""
from __future__ import annotations

import json
import logging

import pytest

from agent_py_agent.agent.user_space import home_layout
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home, home_paths
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaUnavailable,
    owner_quota_enforcer_from_policy,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


def _home(root, identity):
    return home_paths_with_owner(home_paths(root), ensure_owner_home(home_paths(root).root, identity))


@pytest.mark.parametrize("content", [b"", b'{"max_active_agents": 10', b"[]"])
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity("feishu", "user", "ou_fixture")])
def test_a_damaged_quota_file_does_not_stop_that_persons_rounds(tmp_path, caplog, identity, content):
    home = _home(tmp_path, identity)
    path = home.owner_quota_json
    default = path.read_bytes()
    path.write_bytes(content)
    with pytest.raises(OwnerQuotaUnavailable), owner_quota_enforcer_from_policy(home.owner_home_dir).admission():
        pass
    with caplog.at_level(logging.WARNING, logger=home_layout.__name__):
        ensure_my_agent_home(tmp_path) if identity == OwnerIdentity.local_main() else ensure_owner_home(home.root, identity)
    with owner_quota_enforcer_from_policy(home.owner_home_dir).admission():
        pass
    kept, = path.parent.glob("quota.json.damaged-*")
    assert json.loads(path.read_bytes()) == json.loads(default) and kept.read_bytes() == content and kept.name in caplog.text


def test_readable_quota_and_managed_local_users_are_left_alone(tmp_path):
    main, managed = _home(tmp_path, OwnerIdentity.local_main()), _home(tmp_path, OwnerIdentity("local", "user", "7"))
    main.owner_quota_json.write_text('{"max_disk_mb": 512}')
    managed.owner_quota_json.write_bytes(b"")
    ensure_my_agent_home(tmp_path)
    ensure_owner_home(managed.root, OwnerIdentity("local", "user", "7"))
    assert main.owner_quota_json.read_text() == '{"max_disk_mb": 512}' and managed.owner_quota_json.read_bytes() == b""


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity("feishu", "user", "ou_fixture")])
def test_a_quota_file_that_cannot_be_read_stops_neither_the_start_nor_that_person(tmp_path, caplog, identity):
    """管理员用 sudo 改过以后属主不对，服务读不到它：不能因此起不来，也不能把它当成坏文件换掉。"""
    home = _home(tmp_path, identity)
    path = home.owner_quota_json
    path.unlink()
    path.symlink_to(tmp_path / "nowhere.json")  # 测试以 root 运行时 chmod 拦不住读取，断开的链接同样是“有这个文件、读不到”
    with caplog.at_level(logging.WARNING, logger=home_layout.__name__):
        ensure_my_agent_home(tmp_path) if identity == OwnerIdentity.local_main() else ensure_owner_home(home.root, identity)
    assert path.is_symlink() and not list(path.parent.glob("quota.json.damaged-*")) and str(path) in caplog.text
