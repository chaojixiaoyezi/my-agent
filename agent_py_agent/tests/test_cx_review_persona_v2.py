"""人格写入判定与 2a1c45f0a 的差分回归（Codex cxrev2b, 26b1c38ac）。仅使用临时目录。

lead 判为已知差异、不在这里测的三项：数千owner共享外部来源时K随之增长（产品的来源身份策略拒绝home外本地来源，K只来自异常状态）、
平台数P（适配器个数，固定）、大小写敏感卷上名为Users的本地owner被多拒（更严）。见 _full_access_persona_decision 的注释。"""
import os
import stat
from pathlib import Path

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.tests.test_agents_source_repository import choose
from agent_py_agent.tests.test_g017_persona_o1_review import (
    TOOL,
    _baseline_2a1c45f0a_decision,
)
from agent_py_agent.tests.test_persona_write_scan_o1 import _count, _home_fixture


def _gate(root, scope=None):
    return policy.PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=scope)


def _choose(root, home, source):
    repo = AgentsSourceRepository(
        owner=home.relative_to(root / "owners").as_posix(), owner_home=home, path_policy=_gate(root)
    )
    choose(repo, source)


def _warm_cost(gate, path):
    assert gate.check_write(path).allowed
    decision, counts = _count(gate.check_write, path)
    assert decision.allowed
    return sum(counts)


def test_in_home_source_keeps_owner_spelling_for_business_write(tmp_path):
    root = tmp_path.resolve() / "store"
    _, peer = _home_fixture(root, 1)
    other_spelling = peer.with_name(peer.name.upper())
    if not other_spelling.is_dir():
        pytest.skip("需要大小写不敏感卷")
    assert other_spelling.samefile(peer)
    source = peer / "handbook.md"
    source.write_bytes(b"Home instructions\n")
    _choose(root, peer, source)
    ordinary = other_spelling / "workspace/new.txt"
    gate = _gate(root)
    assert gate.check_write(peer / "workspace/new.txt").allowed
    assert _baseline_2a1c45f0a_decision(ordinary, root) is None
    decision = gate.check_write(ordinary)
    assert decision.allowed and not decision.code, f"allowed={decision.allowed} code={decision.code}"


def test_first_refusal_follows_scan_order(tmp_path):
    root = tmp_path.resolve() / "store"
    _, peer = _home_fixture(root, 1)
    local = root / "owners/local/writer"
    local.mkdir()
    document = local / "USER.md"
    document.write_bytes(b"Local user\n")
    (peer / "persona/agents_source.json").write_bytes(b"{")
    reference = _baseline_2a1c45f0a_decision(document, root)
    assert reference is not None and reference.code == TOOL
    decision = _gate(root).check_write(document)
    assert not decision.allowed
    assert decision.code == reference.code


def _baseline_2a1c45f0a_hardlinked_host_file(path: Path, agent_home_root: Path) -> Path | None:
    """保留 2a1c45f0a 的枚举顺序及排除目标自身的判定。"""
    try:
        info = path.stat()
    except OSError:
        return None
    if info.st_nlink < 2 or not stat.S_ISREG(info.st_mode):
        return None
    homes = policy._existing_owner_homes(agent_home_root)
    roots = (
        *(agent_home_root.joinpath(*parts) for parts in policy.HOST_CONFIG_HOME_PARTS),
        *(home.joinpath(*parts) for home in homes
          for parts in (*policy.HOST_CONFIG_OWNER_PARTS, *policy._owner_state_file_parts())),
    )
    candidates = (item for root in roots for item in policy._files_at(root))
    return next((item for item in candidates if item != path and policy._same_file(info, item)), None)


@pytest.mark.parametrize("scoped", [False, True], ids=["local-config", "feishu-state"])
def test_replaced_host_file_releases_old_workspace_copies(tmp_path, scoped):
    root = tmp_path.resolve() / "store"
    main, peer = _home_fixture(root, 1)
    home = peer if scoped else main
    host = home / ("owner_status.json" if scoped else "config/options.json")
    host.parent.mkdir(exist_ok=True)
    host.write_bytes(b"{}")
    doc = home / "workspace/report.json"
    doc.hardlink_to(host)
    (home / "workspace/backup.json").hardlink_to(host)
    gate = _gate(root, home if scoped else None)
    assert _baseline_2a1c45f0a_hardlinked_host_file(doc, root) == host
    assert gate.check_write(doc).code == (
        "PATH_HOST_STATE_WRITE_BLOCKED" if scoped else "PATH_HOST_CONFIG_WRITE_BLOCKED"
    )

    # 宿主原子发布新版。两份工作区副本仍相互链接，期间没有再创建硬链接。
    replacement = host.with_suffix(".new")
    replacement.write_bytes(b'{"revision":2}')
    replacement.replace(host)
    assert doc.stat().st_nlink == 2 and not doc.samefile(host)
    assert _baseline_2a1c45f0a_hardlinked_host_file(doc, root) is None
    assert _baseline_2a1c45f0a_decision(doc, root, home if scoped else None) is None
    decision = gate.check_write(doc)
    assert decision.allowed and not decision.code, f"allowed={decision.allowed} code={decision.code}"


def test_host_link_excludes_target_itself(tmp_path):
    root = tmp_path.resolve() / "store"
    _, peer = _home_fixture(root, 1)
    state = peer / "owner_status.json"
    state.write_bytes(b"{}")
    config = peer / "config/options.json"
    config.parent.mkdir()
    config.hardlink_to(state)
    reference = _baseline_2a1c45f0a_hardlinked_host_file(config, root)
    assert reference == state and policy.host_state_for_path(reference, root) == state
    decision = _gate(root, peer).check_write(config)
    assert not decision.allowed
    assert decision.code == "PATH_HOST_STATE_WRITE_BLOCKED"


def test_source_commit_preserves_owners_access_time(tmp_path):
    """切源允许推进 owners 的修改时间，保留目录原有的访问时间。"""
    root = tmp_path.resolve() / "store"
    _, peer = _home_fixture(root, 1)
    source = peer / "handbook.md"
    source.write_bytes(b"Home instructions\n")
    owners = root / "owners"
    os.utime(owners, ns=(1_700_000_000_000_000_000, owners.stat().st_mtime_ns))
    before = owners.stat()
    _choose(root, peer, source)
    after = owners.stat()
    assert after.st_atime_ns == before.st_atime_ns, "owners atime changed"
