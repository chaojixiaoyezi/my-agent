"""Tests for fs-cut4: fast verified no-follow open in source_descriptor, open_control_directory, source_read_boundary."""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path

import pytest

from agent_py_agent.agent.capability import agents_source_files, agents_source_read_lock
from agent_py_agent.agent.capability._agents_contract_fields import AgentsContractError
from agent_py_agent.agent.capability.agents_source_files import (
    open_control_directory,
    read_source_bytes,
    source_descriptor,
)
from agent_py_agent.agent.capability.agents_source_read_lock import source_read_boundary
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError


def _owner_home(tmp_path: Path, kind: str) -> Path:
    base = (tmp_path / "d1" / "d2" / "d3" / "d4" / "agent_home").resolve()
    if kind == "local":
        home = base / "owners" / "local" / "main"
    else:
        home = base / "owners" / "providers" / "feishu" / "users" / "ou_synth_cut4"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _manual_chain_digest(target: Path) -> str:
    chain = [(p.lstat().st_dev, p.lstat().st_ino) for p in (*reversed(target.parents), target)]
    return sha256(json.dumps(chain, separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_same_answers_source_descriptor_and_read_boundary(tmp_path: Path, owner_kind: str, monkeypatch) -> None:
    home = _owner_home(tmp_path, owner_kind)

    # Missing persona directory and missing control JSON raise FileNotFoundError, not AgentsContractError.
    with pytest.raises(FileNotFoundError):
        with source_descriptor(home / "persona" / "agents_source.json"):
            pass

    ctrl_fd = open_control_directory(home, create=True)
    try:
        assert (os.fstat(ctrl_fd).st_mode & 0o077) == 0
    finally:
        os.close(ctrl_fd)

    with pytest.raises(FileNotFoundError):
        with source_descriptor(home / "persona" / "agents_source.json"):
            pass

    created_path = home / "AGENTS.md"
    with source_read_boundary(home, writing=True):
        with source_descriptor(created_path, writable=True, create=True) as (fd, created_digest):
            os.write(fd, b"# synth rules\n")
            assert (os.fstat(fd).st_mode & 0o077) == 0

    expected_digest = _manual_chain_digest(created_path)
    assert created_digest == expected_digest

    with source_read_boundary(home):
        raw, read_digest = read_source_bytes(created_path, expected_identity=expected_digest)
    assert raw == b"# synth rules\n"
    assert read_digest == expected_digest

    # Monkeypatching open_directory_beneath must remain honored for race-injection tests.
    hook_calls = [0]
    orig_beneath_files = agents_source_files.open_directory_beneath
    orig_beneath_lock = agents_source_read_lock.open_directory_beneath

    def hooked_files(*args, **kwargs):
        hook_calls[0] += 1
        return orig_beneath_files(*args, **kwargs)

    def hooked_lock(*args, **kwargs):
        hook_calls[0] += 1
        return orig_beneath_lock(*args, **kwargs)

    monkeypatch.setattr(agents_source_files, "open_directory_beneath", hooked_files)
    monkeypatch.setattr(agents_source_read_lock, "open_directory_beneath", hooked_lock)
    with source_read_boundary(home):
        read_source_bytes(created_path)
    assert hook_calls[0] >= 4


def test_no_stale_answers_directory_replaced_by_symlink_or_during_boundary(tmp_path: Path) -> None:
    home = _owner_home(tmp_path, "feishu")
    agents_md = home / "AGENTS.md"
    agents_md.write_bytes(b"v1")

    with source_read_boundary(home):
        assert read_source_bytes(agents_md)[0] == b"v1"

    # Replace home mid-boundary with a new directory (new inode) -> exit _verify_home detects identity change.
    replacement = home.with_name("replacement_home")
    replacement.mkdir(mode=0o700)
    archived = home.with_name("archived_home")
    with pytest.raises(AgentsContractError) as changed_exc:
        with source_read_boundary(home):
            home.rename(archived)
            replacement.rename(home)
    assert changed_exc.value.code == "AGENTS_SOURCE_IDENTITY_CHANGED"

    # Replace home with a symlink -> source_read_boundary, read_source_bytes, and open_control_directory refuse.
    home.rmdir()
    home.symlink_to(archived)
    with pytest.raises(AgentsContractError) as lock_exc:
        with source_read_boundary(home):
            pass
    assert lock_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"

    with pytest.raises(AgentsContractError) as read_exc:
        read_source_bytes(agents_md)
    assert read_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"

    with pytest.raises((NoFollowPathError, AgentsContractError)):
        open_control_directory(home, create=False)

    # Ancestor above persona is a symlink while persona itself is a real directory inside target -> still refused!
    with pytest.raises(AgentsContractError) as sub_exc:
        read_source_bytes(home / "AGENTS.md")
    assert sub_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"


def test_no_stale_answers_recreated_inode_second_hard_link_and_non_regular(tmp_path: Path) -> None:
    home = _owner_home(tmp_path, "local")
    doc = home / "AGENTS.md"
    doc.write_bytes(b"same-bytes")
    raw1, digest1 = read_source_bytes(doc)
    assert raw1 == b"same-bytes"

    # 1) Atomic replacement with identical content on a new inode invalidates expected_identity.
    staged = home / "AGENTS.staged"
    staged.write_bytes(b"same-bytes")
    staged.replace(doc)
    with pytest.raises(AgentsContractError) as id_exc:
        read_source_bytes(doc, expected_identity=digest1)
    assert id_exc.value.code == "AGENTS_SOURCE_IDENTITY_CHANGED"
    _, digest2 = read_source_bytes(doc)
    assert digest2 != digest1

    # 2) Parent directory renamed and recreated with new inode invalidates expected_identity.
    sub_dir = home / "docs"
    sub_dir.mkdir(mode=0o700)
    sub_doc = sub_dir / "rules.md"
    sub_doc.write_bytes(b"rules")
    _, sub_digest1 = read_source_bytes(sub_doc)
    sub_old = home / "docs_old"
    sub_dir.rename(sub_old)
    sub_dir.mkdir(mode=0o700)
    (sub_dir / "rules.md").write_bytes(b"rules")
    with pytest.raises(AgentsContractError) as dir_id_exc:
        read_source_bytes(sub_doc, expected_identity=sub_digest1)
    assert dir_id_exc.value.code == "AGENTS_SOURCE_IDENTITY_CHANGED"

    # 3) File given a second hard link (st_nlink == 2) -> refused.
    extra = home / "AGENTS.hardlink"
    os.link(doc, extra)
    try:
        with pytest.raises(AgentsContractError) as hl_exc:
            read_source_bytes(doc)
        assert hl_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"
    finally:
        extra.unlink()

    # 4) File replaced by symlink, directory, or FIFO -> refused.
    doc.unlink()
    other = home / "other.md"
    other.write_bytes(b"other")
    doc.symlink_to(other)
    with pytest.raises(AgentsContractError) as sym_exc:
        read_source_bytes(doc)
    assert sym_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"
    doc.unlink()

    doc.mkdir()
    with pytest.raises(AgentsContractError) as dir_exc:
        read_source_bytes(doc)
    assert dir_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"
    doc.rmdir()

    os.mkfifo(doc)
    with pytest.raises(AgentsContractError) as fifo_exc:
        read_source_bytes(doc)
    assert fifo_exc.value.code == "AGENTS_SOURCE_UNSAFE_PATH"


def test_regression_guard_read_boundary_and_missing_persona_syscalls(tmp_path: Path, monkeypatch) -> None:
    home = _owner_home(tmp_path, "local")
    assert len(home.parts) >= 10

    orig_open = os.open
    open_calls = [0]

    def spy_open(path, flags, mode=0o777, *, dir_fd=None):
        open_calls[0] += 1
        return orig_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", spy_open)

    # 1) source_read_boundary: cut4 opens home directly 3 times (entry + 2 _verify_home) instead of 3 * depth opens.
    open_calls[0] = 0
    with source_read_boundary(home):
        pass
    assert open_calls[0] == 3, f"expected 3 os.open calls for source_read_boundary, got {open_calls[0]}"

    # 2) Missing persona/agents_source.json: cut4 fails in 2 os.open calls (try persona -> ENOENT, open home + fstatat).
    open_calls[0] = 0
    with pytest.raises(FileNotFoundError):
        with source_descriptor(home / "persona" / "agents_source.json"):
            pass
    assert open_calls[0] <= 2, f"expected <=2 os.open calls for missing persona control file, got {open_calls[0]}"
