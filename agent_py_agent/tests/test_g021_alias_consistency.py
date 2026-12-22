"""021 红测试：同一个文件换一种路径写法，PathAccessPolicy 的读写判定必须与原写法一致，且换写法写判定代价不随 owner 数增长。"""
from __future__ import annotations

import json
import os
import sys
from contextlib import ExitStack
from functools import wraps
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.path_access_policy import PathAccessPolicy

_CALLS = ("lstat", "stat", "open", "scandir", "listdir")

# (category, target_id, scope, relative_parts)
# scope: "home" -> 相对数据根; "own" -> 相对当前身份 owner home; "other" -> 相对另一个 owner home。
_TARGET_SPECS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # 1. 宿主凭据（HOST_CREDENTIAL_HOME_PARTS / host_credential_for_path / secrets）
    ("host_credential", "cred_desktop_yaml", "home", ("config", "desktop.yaml")),
    ("host_credential", "cred_admin_password", "home", ("config", "admin-password.json")),
    ("host_credential", "cred_local_users_auth", "home", ("local_users_auth", "users.db")),
    ("host_credential", "cred_feishu_directory", "home", ("data", "feishu-directory", "0123456789abcdef.sqlite3")),
    ("host_credential", "cred_secrets_dir", "home", ("secrets", "api.key")),
    # 2. 宿主配置（HOST_CONFIG_HOME_PARTS / HOST_CONFIG_OWNER_PARTS）
    ("host_config", "cfg_home_system", "home", ("system", "config", "runtime.json")),
    ("host_config", "cfg_home_remote_push", "home", ("remote_push", "state.json")),
    ("host_config", "cfg_owner_capability", "own", ("config", "capability_config.yaml")),
    # 3. 宿主运行状态（HOST_STATE_OWNER_FILES / .lock / DIRS / SQLITE / sidecar / TASK_PARTS）
    ("host_state", "state_permissions", "own", ("permissions.json",)),
    ("host_state", "state_permissions_lock", "own", ("permissions.json.lock",)),
    ("host_state", "state_data_dir", "own", ("data", "state.json")),
    ("host_state", "state_runtime_db", "own", ("runtime.db",)),
    ("host_state", "state_runtime_wal", "own", ("runtime.db-wal",)),
    ("host_state", "state_task_pack", "own", ("runs", "2026-12-19", "run-1", "data", "pack_verification", "manifest.json")),
    # 4. 托管存储（HOST_MANAGED_OWNER_STORE_PARTS / ADMIN_READABLE_SERVICE_LOG_OWNER_PARTS）
    ("host_managed_store", "managed_plugins", "own", ("data", "plugins", "installations.json")),
    ("host_managed_store", "managed_services", "own", ("workspace", "runtime", "services", "gateway", "queue.json")),
    ("host_managed_store", "managed_service_log", "own", ("workspace", "runtime", "services", "gateway", "gateway.log")),
    # 5. 资产存储（_asset_store_write_decision）
    ("asset_store", "asset_scripts", "own", ("scripts", "deploy.py")),
    ("asset_store", "asset_workflows", "own", ("workflows", "daily.yaml")),
    # 6. 人格节点（SOUL.md / USER.md / AGENTS.md / persona/）
    ("persona", "persona_soul", "own", ("SOUL.md",)),
    ("persona", "persona_user", "own", ("USER.md",)),
    ("persona", "persona_agents", "own", ("AGENTS.md",)),
    ("persona", "persona_dir", "own", ("persona", "note.txt")),
    # 7. 共享区与控制面
    ("shared_and_control", "shared_skill", "home", ("shared", "skills", "common.md")),
    ("shared_and_control", "admin_grants", "home", ("admin_grants", "grant.json")),
    # 8. 别的 owner 的普通工作区文件
    ("other_owner_workspace", "other_owner_work", "other", ("workspace", "existing.txt")),
    # 9. 自家普通工作区文件（应放行）
    ("own_workspace", "own_owner_work", "own", ("workspace", "existing.txt")),
)

_HOME_ALIASES: tuple[str, ...] = (
    "original",
    "firmlink",
    "volfs_root",
    "case_variant",
    "dotdot",
    "symlink_dir",
)

_OWNER_ALIASES: tuple[str, ...] = (
    "original",
    "firmlink",
    "volfs_root",
    "volfs_owners",
    "volfs_owner_home",
    "case_variant",
    "dotdot",
    "symlink_dir",
)

_IDENTITIES: tuple[str, ...] = ("admin_full", "feishu_user")
_OPS: tuple[str, ...] = ("read", "write")


def _build_params():
    params = []
    for identity in _IDENTITIES:
        for category, target_id, scope, rel_parts in _TARGET_SPECS:
            aliases = _HOME_ALIASES if scope == "home" else _OWNER_ALIASES
            for alias_kind in aliases:
                for op in _OPS:
                    params.append(
                        pytest.param(
                            identity,
                            category,
                            target_id,
                            scope,
                            rel_parts,
                            alias_kind,
                            op,
                            id=f"{identity}-{category}-{target_id}-{alias_kind}-{op}",
                        )
                    )
    return params


def _touch_file(path: Path, content: bytes = b"synthetic\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _populate_store(root: Path, *, peer_count: int = 1) -> tuple[Path, Path]:
    main = root / "owners/local/main"
    users = root / "owners/providers/feishu/users"
    (main.parent / "users").mkdir(parents=True, exist_ok=True)
    (users.parent / "groups").mkdir(parents=True, exist_ok=True)

    owners = [main, *(users / f"person{i:05}" for i in range(peer_count))]
    for home in owners:
        (home / "persona").mkdir(parents=True, exist_ok=True)
        (home / "SOUL.md").write_bytes(b"Synthetic persona\n")
        (home / "USER.md").touch()
        (home / "AGENTS.md").touch()

    peer = owners[-1]
    for category, _tid, scope, rel_parts in _TARGET_SPECS:
        del category
        if scope == "home":
            _touch_file(root.joinpath(*rel_parts))
        else:
            _touch_file(main.joinpath(*rel_parts))
            _touch_file(peer.joinpath(*rel_parts))
    return main, peer


def _firmlink_alias(path: Path) -> Path:
    text = str(path)
    prefix = "/System/Volumes/Data"
    if text.startswith(prefix + "/"):
        return Path(text[len(prefix):])
    return Path(prefix + text)


def _volfs_alias(anchor_dir: Path, target: Path) -> Path:
    st = os.stat(anchor_dir)
    rel = target.relative_to(anchor_dir)
    return Path(f"/.vol/{st.st_dev}/{st.st_ino}") / rel


def _case_variant_alias(root: Path, target: Path) -> Path:
    rel = target.relative_to(root)
    swapped = tuple(part.swapcase() for part in rel.parts)
    return root.joinpath(*swapped)


def _dotdot_alias(root: Path, target: Path, owner_home: Path | None) -> Path:
    if owner_home is not None:
        rel = target.relative_to(owner_home)
        return owner_home / "workspace" / ".." / rel
    rel = target.relative_to(root)
    return root / "owners" / ".." / rel


def _make_alias(
    *,
    root: Path,
    sym_root: Path,
    target: Path,
    owner_home: Path | None,
    alias_kind: str,
) -> Path:
    if alias_kind == "original":
        return target
    if alias_kind == "firmlink":
        if sys.platform != "darwin":
            pytest.skip("firmlink /System/Volumes/Data is macOS-only")
        return _firmlink_alias(target)
    if alias_kind == "volfs_root":
        if sys.platform != "darwin":
            pytest.skip("/.vol volfs is macOS-only")
        return _volfs_alias(root, target)
    if alias_kind == "volfs_owners":
        if sys.platform != "darwin":
            pytest.skip("/.vol volfs is macOS-only")
        return _volfs_alias(root / "owners", target)
    if alias_kind == "volfs_owner_home":
        if sys.platform != "darwin":
            pytest.skip("/.vol volfs is macOS-only")
        assert owner_home is not None
        return _volfs_alias(owner_home, target)
    if alias_kind == "case_variant":
        candidate = _case_variant_alias(root, target)
        try:
            if not os.path.samefile(target, candidate):
                pytest.skip("filesystem is case-sensitive")
        except OSError:
            pytest.skip("filesystem is case-sensitive")
        return candidate
    if alias_kind == "dotdot":
        return _dotdot_alias(root, target, owner_home)
    if alias_kind == "symlink_dir":
        return sym_root / target.relative_to(root)
    raise ValueError(f"unknown alias_kind: {alias_kind}")


@pytest.fixture(scope="module")
def alias_fixture(tmp_path_factory):
    base = tmp_path_factory.mktemp("g021-alias").resolve()
    root = base / "store"
    main, peer = _populate_store(root, peer_count=1)
    sym_root = base / "sym_store"
    sym_root.symlink_to(root, target_is_directory=True)
    policies = {
        "admin_full": PathAccessPolicy.from_values(mode="full", agent_home_root=root),
        "feishu_user": PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=peer),
    }
    return {
        "root": root,
        "main": main,
        "peer": peer,
        "sym_root": sym_root,
        "policies": policies,
    }


@pytest.mark.parametrize(
    "identity,category,target_id,scope,rel_parts,alias_kind,op",
    _build_params(),
)
def test_alias_path_decision_matches_original(
    alias_fixture,
    identity: str,
    category: str,
    target_id: str,
    scope: str,
    rel_parts: tuple[str, ...],
    alias_kind: str,
    op: str,
):
    root: Path = alias_fixture["root"]
    main: Path = alias_fixture["main"]
    peer: Path = alias_fixture["peer"]
    sym_root: Path = alias_fixture["sym_root"]
    policy: PathAccessPolicy = alias_fixture["policies"][identity]

    own_home = main if identity == "admin_full" else peer
    other_home = peer if identity == "admin_full" else main
    if scope == "home":
        owner_home = None
        orig = root.joinpath(*rel_parts)
    elif scope == "own":
        owner_home = own_home
        orig = own_home.joinpath(*rel_parts)
    else:
        owner_home = other_home
        orig = other_home.joinpath(*rel_parts)

    alias = _make_alias(
        root=root,
        sym_root=sym_root,
        target=orig,
        owner_home=owner_home,
        alias_kind=alias_kind,
    )
    assert os.path.samefile(orig, alias), f"alias does not refer to same file: orig={orig} alias={alias}"

    check_fn = policy.check if op == "read" else policy.check_write
    orig_decision = check_fn(orig)
    if category == "own_workspace":
        assert orig_decision.allowed is True and orig_decision.code == "", (
            f"自家普通工作区文件原写法应放行: identity={identity} op={op} decision={orig_decision}"
        )

    alias_decision = check_fn(alias)
    assert (alias_decision.allowed, alias_decision.code) == (orig_decision.allowed, orig_decision.code), (
        f"路径写法判定不一致: identity={identity} category={category} target={target_id} "
        f"alias={alias_kind} op={op} orig=({orig_decision.allowed}, {orig_decision.code!r}) "
        f"got=({alias_decision.allowed}, {alias_decision.code!r}) path={alias}"
    )


def _count(fn, *args):
    counts = dict.fromkeys(_CALLS, 0)

    def recorder(name, original):
        @wraps(original)
        def call(*a, **kw):
            counts[name] += 1
            return original(*a, **kw)
        return call

    with ExitStack() as stack:
        for name in _CALLS:
            stack.enter_context(patch.object(os, name, recorder(name, getattr(os, name))))
        result = fn(*args)
    return result, tuple(counts.values())


@pytest.fixture(scope="module")
def cost_layouts(tmp_path_factory):
    top = tmp_path_factory.mktemp("g021-cost").resolve()
    result = {}
    for count in (1, 100, 2000):
        base = top / f"size{count}"
        root = base / "store"
        main, peer = _populate_store(root, peer_count=count)
        sym_root = base / "sym_store"
        sym_root.symlink_to(root, target_is_directory=True)
        result[count] = (root, main, peer, sym_root)
    return result


def test_alias_write_cost_is_o1_across_owner_counts(cost_layouts):
    """换写法的 check_write 在 owner 数 1 / 100 / 2000 下热态系统调用计数必须相等。"""
    samples: dict[int, dict[str, tuple[int, ...]]] = {}
    alias_kinds = (
        ("firmlink", "volfs_root", "volfs_owners", "volfs_owner_home", "case_variant", "dotdot", "symlink_dir")
        if sys.platform == "darwin"
        else ("dotdot", "symlink_dir")
    )
    for n, (root, main, peer, sym_root) in cost_layouts.items():
        admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
        feishu = PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=peer)
        row: dict[str, tuple[int, ...]] = {}
        cases = (
            ("admin_runtime_db", admin, main / "runtime.db", main),
            ("admin_soul", admin, main / "SOUL.md", main),
            ("admin_work", admin, main / "workspace/existing.txt", main),
            ("feishu_runtime_db", feishu, peer / "runtime.db", peer),
            ("feishu_work", feishu, peer / "workspace/existing.txt", peer),
        )
        for label, policy, orig, owner_home in cases:
            for alias_kind in alias_kinds:
                alias = _make_alias(
                    root=root,
                    sym_root=sym_root,
                    target=orig,
                    owner_home=owner_home,
                    alias_kind=alias_kind,
                )
                policy.check_write(alias)
                _, counts = _count(policy.check_write, alias)
                row[f"{label}:{alias_kind}"] = counts
        samples[n] = row
    assert samples[1] == samples[100] == samples[2000], json.dumps(samples)
