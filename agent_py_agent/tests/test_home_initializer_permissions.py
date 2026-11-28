"""共享和所有者资源的真实权限、既有种子与符号链接保护。"""
import os
import stat

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    resolve_owner_home,
)


@pytest.mark.parametrize("mask", [0o002, 0o022, 0o077])
def test_new_host_and_owner_resources_are_private(tmp_path, mask):
    home = tmp_path / "private-home"
    previous = os.umask(mask)
    try:
        ensure_my_agent_home(home)
        owner = ensure_owner_home(home, OwnerIdentity.provider_user("test", "one"))
    finally:
        os.umask(previous)
    for path in (home, home / "config", owner.home_dir):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in (home / "templates/SOUL.md", owner.soul_md):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _case(tmp_path, kind):
    home = tmp_path / "home"
    if kind == "shared":
        return home, lambda: ensure_my_agent_home(home), home / "templates", home / "templates/SOUL.md"
    owner = OwnerIdentity.provider_user("test", "one")
    result = resolve_owner_home(home, owner)
    return home, lambda: ensure_owner_home(home, owner), result.home_dir, result.soul_md


@pytest.mark.parametrize("kind", ["shared", "owner"])
def test_existing_safe_directory_and_custom_seed_are_unchanged(tmp_path, kind):
    _, initialize, directory, seed = _case(tmp_path, kind)
    directory.mkdir(parents=True)
    directory.chmod(0o755)
    seed.write_text("custom persona", encoding="utf-8")
    seed.chmod(0o644)
    before = (directory.stat().st_ino, directory.stat().st_mode, seed.stat().st_ino, seed.stat().st_mode, seed.read_bytes())
    initialize()
    assert (directory.stat().st_ino, directory.stat().st_mode, seed.stat().st_ino, seed.stat().st_mode, seed.read_bytes()) == before


@pytest.mark.parametrize("kind", ["shared", "owner"])
def test_managed_directory_symlink_is_rejected_before_external_seed(tmp_path, kind):
    _, initialize, directory, _ = _case(tmp_path, kind)
    directory.parent.mkdir(parents=True)
    external = tmp_path / "unrelated_owner"
    external.mkdir()
    (external / "sentinel").write_bytes(b"untouched")
    directory.symlink_to(external, target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        initialize()
    assert sorted(p.name for p in external.iterdir()) == ["sentinel"]
    assert (external / "sentinel").read_bytes() == b"untouched"


@pytest.mark.parametrize("kind", ["shared", "owner"])
def test_seed_symlink_is_rejected_without_touching_target(tmp_path, kind):
    _, initialize, directory, seed = _case(tmp_path, kind)
    directory.mkdir(parents=True)
    external = tmp_path / "external.txt"
    external.write_bytes(b"untouched")
    seed.symlink_to(external)
    with pytest.raises(NoFollowPathError):
        initialize()
    assert external.read_bytes() == b"untouched"
    assert seed.is_symlink()


def test_portable_canonical_root_rejects_internal_link_and_default_anchor_is_preserved(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs

    root = tmp_path / "root"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (root / "linked").symlink_to(external, target_is_directory=True)
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    with pytest.raises(NoFollowPathError):
        nofollow_fs.ensure_private_dir(root / "linked/new", canonical_root=root)
    assert list(external.iterdir()) == []
    nofollow_fs.ensure_private_dir(root / "linked/new")
    assert stat.S_IMODE((external / "new").stat().st_mode) == 0o700


def test_portable_exclusive_seed_loses_create_race_without_overwriting(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs

    target = tmp_path / "seed.txt"
    original_open = os.open
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)

    def concurrent_create(path, flags, mode=0o777, **kwargs):
        target.write_bytes(b"winner")
        return original_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(nofollow_fs.os, "open", concurrent_create)
    with pytest.raises(FileExistsError):
        nofollow_fs.create_private_file_beneath(tmp_path, (target.name,))
    assert target.read_bytes() == b"winner"


@pytest.mark.parametrize("location", ["root", "shared_parent", "category"])
def test_builtin_mirror_rejects_root_or_parent_symlink_without_external_write(tmp_path, monkeypatch, location):
    from agent_py_agent.agent.capability import builtin_seed

    source = tmp_path / "source"
    skill = source / "category/one"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# skill", encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    target = shared / "builtin"
    external = tmp_path / "external"
    external.mkdir()
    (external / "sentinel").write_bytes(b"untouched")
    if location == "root":
        target.symlink_to(external, target_is_directory=True)
    elif location == "shared_parent":
        shared.rmdir()
        shared.symlink_to(external, target_is_directory=True)
    else:
        target.mkdir()
        original_rmtree = builtin_seed.shutil.rmtree

        def insert_category_link(path, **kwargs):
            original_rmtree(path, **kwargs)
            target.mkdir()
            (target / "category").symlink_to(external, target_is_directory=True)

        monkeypatch.setattr(builtin_seed.shutil, "rmtree", insert_category_link)
    with pytest.raises(NoFollowPathError):
        builtin_seed._mirror_builtin(source, target)
    assert sorted(p.name for p in external.iterdir()) == ["sentinel"]
    assert (external / "sentinel").read_bytes() == b"untouched"
