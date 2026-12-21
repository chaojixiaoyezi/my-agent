"""017 审查红测试：Full Access 人格保护从全量扫描改为按相关 owner 判定后的缺陷复现。

每条测试对应报告中的一个独立问题，仅用临时目录合成数据，不改产品文件，不用 sleep 或墙钟。
问题 8（来源配置落盘到刷新备忘之间的瞬间）与原判定“先查后写”的竞争同级，lead 判为已知差异，写在
_full_access_persona_decision 的注释里，不在这里测。
"""
import os
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.path_access_policy import (
    AgentsSourceProtectionError,
    PathAccessDecision,
    PathAccessPolicy,
    _current_persona_owner_memo,
    _persona_home_write_decision,
    _persona_owner_homes,
    persona_write_decision,
)
from agent_py_agent.tests.test_agents_source_repository import choose
from agent_py_agent.tests.test_persona_write_scan_o1 import _count, _home_fixture

TOOL = "PERSONA_WRITE_REQUIRES_TOOL"
INVALID = "PATH_AGENTS_SOURCE_PROTECTION_INVALID"


def _baseline_2a1c45f0a_decision(
    path: Path, agent_home_root: Path, owner_home: Path | None = None
) -> PathAccessDecision | None:
    """2a1c45f0a 原版全量扫描 persona_write_decision 对照实现。"""
    try:
        homes = (owner_home,) if owner_home is not None else _persona_owner_homes(agent_home_root)
    except (AgentsSourceProtectionError, OSError, RuntimeError):
        return PathAccessDecision(
            False, INVALID, "无法安全枚举人格保护范围", str(agent_home_root)
        )
    for home in homes:
        decision = _persona_home_write_decision(path, home)
        if decision is not None:
            return decision
    return None


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="requires case-insensitive filesystem where Path.resolve preserves input case",
)
def test_g017_01_case_variant_target_with_configured_source_matches_full_scan(tmp_path):
    """问题 1 (path_access_policy.py:2248,2259,2276): 大小写不同的目标路径覆盖了 memo.special 的规范路径，误拒普通业务写入。"""
    root = (tmp_path / "store").resolve()
    main, peer = _home_fixture(root, 1)
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    external = (tmp_path / "outside/handbook.md").resolve()
    external.parent.mkdir(parents=True)
    external.write_bytes(b"Ordinary project notes\n")
    repo = AgentsSourceRepository(
        owner=peer.relative_to(root / "owners").as_posix(),
        owner_home=peer,
        path_policy=admin,
    )
    choose(repo, external)

    upper_target = root / "owners/providers/feishu/users/PERSON00000/workspace/new.txt"
    assert _baseline_2a1c45f0a_decision(upper_target, root) is None
    decision = admin.check_write(upper_target)
    assert decision.allowed and decision.code == ""


def test_g017_02_local_owner_named_capital_users_keeps_persona_protection(tmp_path):
    """问题 2 (path_access_policy.py:2243,2268-2269): owners/local/Users 被折叠成 local/users 容器，漏拦其人格文件。"""
    root = (tmp_path / "store").resolve()
    owner_users = root / "owners/local/Users"
    (owner_users / "persona").mkdir(parents=True)
    (owner_users / "SOUL.md").write_bytes(b"Synthetic persona\n")
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)

    target = owner_users / "SOUL.md"
    baseline = _baseline_2a1c45f0a_decision(target, root)
    assert baseline is not None and baseline.code == TOOL

    decision = admin.check_write(target)
    assert not decision.allowed and decision.code == TOOL


def test_g017_03_unresolved_dotdot_and_external_symlink_in_persona_write_decision(tmp_path):
    """问题 3 (path_access_policy.py:2060,2085-2091): persona_write_decision 未先解析 .. 与外部符号链接就挑相关 owner，导致漏拦。"""
    root = (tmp_path / "store").resolve()
    _, peer = _home_fixture(root, 1)

    dotdot_target = root / "owners/local/../providers/feishu/users/person00000/SOUL.md"
    ext_symlink = (tmp_path / "outside/peer-soul-link.md")
    ext_symlink.parent.mkdir(parents=True)
    ext_symlink.symlink_to(peer / "SOUL.md")

    for target in (dotdot_target, ext_symlink):
        baseline = _baseline_2a1c45f0a_decision(target, root)
        assert baseline is not None and baseline.code == TOOL
        current = persona_write_decision(target, root)
        assert current is not None and current.code == TOOL


def test_g017_04_symlinked_owners_layout_root_fails_closed_like_full_scan(tmp_path):
    """问题 4 (path_access_policy.py:2117,2128): root/owners 本身是符号链接且含来源配置时，realpath 消除了符号链接，未按原版失败关闭。"""
    alt_root = (tmp_path / "alt_store").resolve()
    alt_main, _ = _home_fixture(alt_root, 1)
    alt_admin = PathAccessPolicy.from_values(mode="full", agent_home_root=alt_root)
    external = (tmp_path / "outside/rules.md").resolve()
    external.parent.mkdir(parents=True)
    external.write_bytes(b"# Rules\n- Keep exact contract.\n")
    repo = AgentsSourceRepository(owner="local/main", owner_home=alt_main, path_policy=alt_admin)
    choose(repo, external)

    root = (tmp_path / "linked_store").resolve()
    root.mkdir()
    (root / "owners").symlink_to(alt_root / "owners", target_is_directory=True)
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)

    ordinary = (tmp_path / "outside/ordinary.txt").resolve()
    baseline = _baseline_2a1c45f0a_decision(ordinary, root)
    assert baseline is not None and baseline.code == INVALID

    decision = admin.check_write(ordinary)
    assert not decision.allowed and decision.code == INVALID


def test_g017_05_symlinked_owner_added_after_memo_warm_is_rejected(tmp_path):
    """问题 5 (path_access_policy.py:2104-2107,2115-2121): 备忘热态后深层布局新增符号链接 owner 目录不改 owners mtime，导致漏检。"""
    root = (tmp_path / "store").resolve()
    main, peer = _home_fixture(root, 1)
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    assert admin.check_write(main / "workspace/first.txt").allowed

    elsewhere = (tmp_path / "elsewhere-home").resolve()
    elsewhere.mkdir()
    (elsewhere / "SOUL.md").write_bytes(b"Synthetic persona\n")
    link = peer.parent / "person99999"
    link.symlink_to(elsewhere, target_is_directory=True)

    baseline = _baseline_2a1c45f0a_decision(main / "workspace/second.txt", root)
    assert baseline is not None and baseline.code == INVALID

    decision = admin.check_write(main / "workspace/second.txt")
    assert not decision.allowed and decision.code == INVALID


def test_g017_06_configured_owners_with_in_home_sources_do_not_cause_on_syscalls(tmp_path):
    """问题 6 (path_access_policy.py:2216,2249,2094-2097): 各用户配置自家目录内 AGENTS 来源后全进 memo.special，每次检查退化回 O(N)。"""
    samples = {}
    for count in (1, 20, 100):
        root = (tmp_path / f"size_{count}/store").resolve()
        main, _ = _home_fixture(root, count)
        admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
        for idx in range(count):
            peer = root / f"owners/providers/feishu/users/person{idx:05}"
            rulebook = peer / "rulebook.md"
            rulebook.write_bytes(b"# Rules\n- Stay concise.\n")
            repo = AgentsSourceRepository(
                owner=f"providers/feishu/users/person{idx:05}",
                owner_home=peer,
                path_policy=admin,
            )
            choose(repo, rulebook)
        assert admin.check_write(main / "workspace/new.txt").allowed
        decision, counts = _count(admin.check_write, main / "workspace/new.txt")
        assert decision.allowed
        samples[count] = counts

    assert samples[1] == samples[20] == samples[100], f"syscalls grew with N: {samples}"


def test_g017_07_hardlinked_ordinary_file_write_cost_does_not_grow_with_owner_count(tmp_path):
    """问题 7 (path_access_policy.py:397,697,751-761): 写任意多硬链接普通业务文件时 _hardlinked_host_file 仍扫全部用户，代价 O(N)。"""
    fixtures = {}
    for count in (1, 20, 100):
        root = (tmp_path / f"hl_{count}/store").resolve()
        main, _ = _home_fixture(root, count)
        admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
        outside = (tmp_path / f"hl_{count}/outside").resolve()
        outside.mkdir()
        linked_file = outside / "linked-business.txt"
        os.link(main / "workspace/existing.txt", linked_file)
        fixtures[count] = (root, main, admin, outside, linked_file)

    samples = {}
    for count, (root, _main, admin, _outside, linked_file) in fixtures.items():
        # 先在刚建完目录时预热一次（Linux 上可能仍落在粗时钟同刻度内），再等布局离开当前粗时钟刻度后直接测下一次：
        # 验证第一次 check_write 内部 memo 换代不会让后续已过刻度的调用退化回 O(N)。
        assert admin.check_write(linked_file).allowed
        while _current_persona_owner_memo(root).recent_directories():
            pass
        decision, counts = _count(admin.check_write, linked_file)
        assert decision.allowed
        samples[count] = counts

    assert samples[1] == samples[20] == samples[100], f"syscalls grew with N: {samples}"

    # 补充断言：布局容器确实刚改过（新增 owner 及其硬链接宿主状态文件）时，必须重查该容器一次并拦住硬链接写入；
    # 重查完成且离开当前粗时钟刻度后，再次检查普通硬链接业务文件回到同一 O(1) 热态计数。
    root_20, _main_20, admin_20, outside_20, linked_20 = fixtures[20]
    added_owner = root_20 / "owners/providers/feishu/users/person99999"
    (added_owner / "persona").mkdir(parents=True)
    (added_owner / "SOUL.md").write_bytes(b"Synthetic persona\n")
    host_state = added_owner / "permissions.json"
    host_state.write_bytes(b"{}\n")
    linked_host = outside_20 / "linked-permissions.json"
    os.link(host_state, linked_host)

    blocked, recheck_counts = _count(admin_20.check_write, linked_host)
    assert not blocked.allowed and blocked.code == "PATH_HOST_STATE_WRITE_BLOCKED"
    assert recheck_counts[1] > samples[20][1], (recheck_counts, samples[20])

    while _current_persona_owner_memo(root_20).recent_directories():
        pass
    assert admin_20.check_write(linked_20).allowed
    settled_decision, settled_counts = _count(admin_20.check_write, linked_20)
    assert settled_decision.allowed
    assert settled_counts == samples[20], (settled_counts, samples[20])


def test_g017_09_owner_segment_named_owners_invalidates_memo_on_source_change(tmp_path):
    """问题 9 (path_access_policy.py:676-678,2350-2353): 规范用户 ID 为 owners 时 persona_sources_changed 刷错目录，备忘永久不失效并放行外部来源。"""
    root = (tmp_path / "store").resolve()
    main, _ = _home_fixture(root, 1)
    named_owners = root / "owners/providers/feishu/users/owners"
    (named_owners / "persona").mkdir(parents=True)
    (named_owners / "SOUL.md").write_bytes(b"Synthetic persona\n")
    (named_owners / "AGENTS.md").write_bytes(b"# Default\n")

    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    assert admin.check_write(main / "workspace/init.txt").allowed

    external = (tmp_path / "outside/shared-handbook.md").resolve()
    external.parent.mkdir(parents=True)
    external.write_bytes(b"# Shared Rules\n- Follow user instructions.\n")
    repo = AgentsSourceRepository(
        owner="providers/feishu/users/owners",
        owner_home=named_owners,
        path_policy=admin,
    )
    choose(repo, external)

    baseline = _baseline_2a1c45f0a_decision(external, root)
    assert baseline is not None and not baseline.allowed

    decision = admin.check_write(external)
    assert not decision.allowed


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="the /System/Volumes/Data firmlink exists only on macOS",
)
def test_g017_10_data_volume_alias_of_store_root_itself_is_protected(tmp_path):
    """问题 10 (path_access_policy.py:2226-2237): _persona_alias_candidate 只匹配祖先中的 owners，漏映 /System/Volumes/Data/<root> 数据根自身别名。"""
    root = (tmp_path / "store").resolve()
    _home_fixture(root, 1)
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)

    alias_root = Path("/System/Volumes/Data" + str(root))
    assert os.path.samestat(alias_root.stat(), root.stat())
    assert not admin.check_write(root).allowed
    assert admin.check_write(root).code == TOOL
    assert not admin.check_write(alias_root / "owners").allowed

    decision = admin.check_write(alias_root)
    assert not decision.allowed and decision.code == TOOL
