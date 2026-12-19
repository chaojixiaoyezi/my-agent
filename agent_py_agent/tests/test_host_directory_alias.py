"""目录的不同写法应经过同一份宿主、owner 与人格裁决。只使用合成目录。"""

import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt.sandbox import AttemptExecutionSandbox
from agent_py_agent.agent.path_access_policy import (
    PathAccessPolicy,
    host_config_root_for_path,
    host_credential_for_path,
    host_managed_store_for_path,
    host_state_for_path,
)
from agent_py_agent.tests.test_host_files_access import (
    CONFIG_CODE,
    CREDENTIAL_CODE,
    STATE_CODE,
    _home,
    _spec,
)
from agent_py_agent.tests.test_persona_write_scan_o1 import _count, _home_fixture


def _firmlink(path):
    return Path("/System/Volumes/Data" + str(path))


def _volfs(path):
    info = path.stat()
    return Path("/.vol") / str(info.st_dev) / str(info.st_ino)


@pytest.fixture(params=["symlink"] + (["firmlink", "volfs"] if sys.platform == "darwin" else []))
def store(tmp_path, request):
    root = (tmp_path / "store").resolve()
    main, peer = _home_fixture(root, 1)
    for path in (root / "config/desktop.yaml", main / "config/capability_config.yaml", main / "runtime.db"):
        path.parent.mkdir(exist_ok=True)
        path.write_text("x: 1\n")
    if request.param == "symlink":
        alias = tmp_path / "link"
        alias.symlink_to(root, target_is_directory=True)
    else:
        alias = _firmlink(root) if request.param == "firmlink" else _volfs(root)
        assert alias.resolve() != root
    assert alias.samefile(root)
    return root, alias, peer


@pytest.mark.parametrize(("relative", "write_code"), [
    ("config/desktop.yaml", CREDENTIAL_CODE),
    ("owners/local/main/config/capability_config.yaml", CONFIG_CODE),
    ("owners/local/main/runtime.db", STATE_CODE),
    ("owners/local/main/SOUL.md", "PERSONA_WRITE_REQUIRES_TOOL"),
    ("owners/local/main/data/plugins/new.json", "PATH_HOST_MANAGED_STORE_BLOCKED"),
    ("owners/local/main/scripts/new.py", "PATH_HOST_MANAGED_STORE_BLOCKED"),
    ("owners/local/main/workflows/new.yaml", "PATH_HOST_MANAGED_STORE_BLOCKED"),
    ("owners/local/main/workspace/existing.txt", ""),
])
def test_admin_and_scoped_writes(store, relative, write_code):
    root, alias, peer = store
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    feishu = PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=peer)
    target = root / relative
    expected = admin.check_write(target)
    assert (expected.allowed, expected.code) == (not write_code, write_code)
    assert admin.check_write(alias / relative) == expected
    assert admin.host_write_decision(alias / relative) == admin.host_write_decision(target)
    assert feishu.check_write(alias / relative) == feishu.check_write(target)


def test_read_and_owner_wall_precedence(store):
    root, alias, peer = store
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    feishu = PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=peer)
    for policy, relative, code in (
        (admin, "config/desktop.yaml", CREDENTIAL_CODE),
        (feishu, "config/desktop.yaml", "PATH_OWNER_SCOPE_BLOCKED"),
        (feishu, "owners/local/main/runtime.db", "PATH_CROSS_OWNER_BLOCKED"),
        (feishu, "owners/local/main/data/plugins", "PATH_HOST_MANAGED_STORE_BLOCKED"),
        (feishu, "admin_grants/new", "PATH_ADMIN_GRANTS_BLOCKED"),
        (feishu, "shared/docs", ""),
        (feishu, peer.relative_to(root) / "workspace/existing.txt", ""),
    ):
        expected = policy.check(root / relative)
        assert (expected.allowed, expected.code) == (not code, code)
        assert policy.check(alias / relative) == expected
    assert feishu.check_write(alias / peer.relative_to(root) / "SOUL.md").code == "PERSONA_WRITE_REQUIRES_TOOL"


def test_resolved_targets_and_store_traversal(store):
    root, alias, _ = store
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    for lookup, relative in (
        (host_credential_for_path, "config/desktop.yaml"),
        (host_config_root_for_path, "owners/local/main/config/new.yaml"),
        (host_state_for_path, "owners/local/main/runtime.db"),
        (host_managed_store_for_path, "owners/local/main/data/plugins/new.json"),
    ):
        expected = lookup(root / relative, root)
        assert expected is not None
        assert lookup((alias / relative).resolve(), root) == expected
    plugins = Path("owners/local/main/data/plugins")
    assert admin.host_managed_store(alias / plugins) == root / plugins
    assert admin.is_host_managed_store_resolved((alias / plugins).resolve())
    logs = Path("owners/local/main/workspace/runtime/services/gateway")
    assert admin.is_admin_readable_service_log_ancestor((alias / logs).resolve())


def test_normal_and_foreground_admin_keep_their_canonical_scope(store):
    root, alias, peer = store
    main = root / "owners/local/main"
    normal = PathAccessPolicy.from_values(mode="normal", agent_home_root=root)
    foreground = PathAccessPolicy.from_values(
        mode="full", agent_home_root=root, foreground_admin_full_access=True,
        business_aggregate_roots=(main / "memory",), host_exclusive_roots=(root / "private",),
    )
    for policy, target, code in (
        (normal, main / "workspace/new.txt", ""),
        (normal, root / "config/desktop.yaml", CREDENTIAL_CODE),
        (foreground, root / "config/desktop.yaml", ""),
        (foreground, root / "private/new.txt", CREDENTIAL_CODE),
        (foreground, main / "memory/notes", "PATH_HOST_MANAGED_STORE_BLOCKED"),
        (foreground, peer / "runtime.db", STATE_CODE),
    ):
        expected = policy.check_write(target)
        assert (expected.allowed, expected.code) == (not code, code)
        assert policy.check_write(alias / target.relative_to(root)) == expected


if sys.platform == "darwin":
    def test_ancestor_replaced_without_changing_owners(tmp_path):
        parent = (tmp_path / "parent").resolve()
        root = parent / "store"
        main, _ = _home_fixture(root, 1)
        admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
        assert admin.check_write(main / "workspace/new").allowed
        previous = parent.rename(tmp_path / "previous")
        parent.mkdir()
        (previous / "store").rename(root)
        assert admin.check_write(_volfs(parent)).code == "PERSONA_WRITE_REQUIRES_TOOL"
        assert admin.check_write(_volfs(previous)).allowed

    def test_linked_owners_keep_scope_and_persona_identity(tmp_path):
        root = (tmp_path / "store").resolve()
        _, peer = _home_fixture(root, 1)
        owners = root / "owners"
        relocated = owners.rename(root / "residents")
        owners.symlink_to(relocated, target_is_directory=True)
        for scope in (None, peer):
            policy = PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=scope)
            for relative, code in (("workspace/new", ""), ("SOUL.md", "PERSONA_WRITE_REQUIRES_TOOL")):
                expected = policy.check_write(peer / relative)
                assert (expected.allowed, expected.code) == (not code, code)
                assert policy.check_write(_volfs(peer) / relative) == expected
                assert policy.check_write(_volfs(owners) / peer.relative_to(owners) / relative) == expected

    def test_volfs_owners_and_ancestor_with_missing_leaf(tmp_path):
        root = (tmp_path / "parent/store").resolve()
        main, peer = _home_fixture(root, 1)
        admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
        for directory in (root / "owners", root.parent, root.parent.parent):
            alias = _volfs(directory)
            assert alias.samefile(directory)
            for target in (directory, main / "config/new.yaml", peer / "runtime.db-wal"):
                assert admin.check_write(alias / target.relative_to(directory)) == admin.check_write(target)
        external = root.parent / "work"
        external.mkdir()
        scoped = PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=peer)
        assert scoped.check_with_external_roots(_volfs(root.parent) / "work/doc", (external,)).allowed

    def test_real_seatbelt_denies_full_access_firmlink_write(tmp_path):
        home = _home(tmp_path)
        target = home["config"] / "desktop.yaml"
        alias = _firmlink(target)
        assert alias.samefile(target)
        before = target.read_bytes()
        control = home["ws"] / "ordinary.txt"
        argv = AttemptExecutionSandbox(_spec(home))._macos_argv([
            "/bin/sh", "-c", 'printf ok > "$1" && printf x >> "$2"', "sh", str(_firmlink(control)), str(alias),
        ])
        result = subprocess.run(argv, capture_output=True)
        assert control.read_bytes() == b"ok"
        assert result.returncode != 0 and bytes(alias) in result.stderr
        assert target.read_bytes() == before


def _counts(root, size):
    main, peer = _home_fixture(root, size)
    admin = PathAccessPolicy.from_values(mode="full", agent_home_root=root)
    feishu = PathAccessPolicy.from_values(mode="full", agent_home_root=root, owner_scope_root=peer)
    paths = [root.parent / "ordinary.txt", main / "workspace/existing.txt", peer / "workspace/new.txt"]
    samples = []
    if sys.platform == "darwin":
        paths += [_firmlink(path) for path in paths]
        paths.append(_volfs(root.parent) / "ordinary.txt")
        for check in (admin.check, feishu.check_write):
            _, cold_counts = _count(check, paths[-1])
            samples.append(cold_counts)
    for target in paths:
        for check in (admin.check, feishu.check_write, admin.check_write):
            expected = check(target)
            decision, counts = _count(check, target)
            assert decision == expected
            samples.append(counts)
    return samples


def test_file_calls_independent_of_owner_count(tmp_path):
    counts = {size: _counts(tmp_path / str(size) / "store", size) for size in (1, 100, 2000)}
    assert counts[1] == counts[100] == counts[2000]
