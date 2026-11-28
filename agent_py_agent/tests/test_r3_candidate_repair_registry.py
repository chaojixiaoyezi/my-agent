"""候选修复需求的持久合并、轮转和路径授权。"""
import errno
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.gateway_parts import recovery_pending_index as projection
from agent_py_agent.agent.memory_store import candidate_index_repair as repair
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    home_paths_with_owner,
    owner_identity_from_owner_id,
    resolve_owner_home,
)


def _scoped(base, owner_id):
    owner = resolve_owner_home(base.root, owner_identity_from_owner_id(owner_id))
    home = home_paths_with_owner(base, owner)
    home.owner_memory_candidates_jsonl.parent.mkdir(mode=0o700, parents=True)
    home.owner_memory_candidates_jsonl.write_bytes(b"original\n")
    return home


@pytest.fixture
def host(tmp_path):
    base = home_paths(tmp_path)
    base.cache_dir.mkdir(mode=0o700)
    return base


def test_empty_lane_and_rejected_publication_leave_no_files(tmp_path):
    base = home_paths(tmp_path)
    assert not repair.step(base, pytest.fail)
    assert not list(tmp_path.iterdir())
    home = _scoped(base, "local/bob")
    with pytest.raises(FileNotFoundError):
        repair.publish(home)
    assert not base.cache_dir.exists()
    base.cache_dir.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="source"):
        repair.publish(replace(home, owner_memory_candidates_jsonl=tmp_path / "spoof"))
    with pytest.raises(BlockingIOError):
        repair.publish(home, deadline=time.monotonic() - 1)
    token = CancellationToken()
    token.cancel()
    with bind_cancellation_token(token), pytest.raises(ToolCancelled):
        repair.publish(home)
    assert not list(base.cache_dir.iterdir())


def test_no_parent_resurrection_between_check_and_lock_birth(host, monkeypatch):
    home = _scoped(host, "local/bob")
    original = projection._existing_parent_lock

    def lose_parent(path, parent_fd, verify):
        host.cache_dir.rmdir()
        return original(path, parent_fd, verify)

    monkeypatch.setattr(projection, "_existing_parent_lock", lose_parent)
    with pytest.raises((OSError, ValueError)):
        repair.publish(home)
    assert not host.cache_dir.exists()


def test_republish_during_completion_keeps_new_demand_and_unregisters(host):
    home = _scoped(host, "providers/feishu/groups/team")
    wakes = []
    unregister = repair.register_waker(host.root, lambda: wakes.append(True))
    claimed, release = threading.Event(), threading.Event()
    paths = []

    def advance(scoped):
        paths.append(scoped.owner_memory_candidates_jsonl)
        claimed.set()
        assert release.wait(15)
        return True

    try:
        repair.publish(home)
        repair.publish(home)
        assert wakes == [True]
        with ThreadPoolExecutor(max_workers=1) as workers:
            worker = workers.submit(repair.step, host, advance)
            try:
                assert claimed.wait(15)
                repair.publish(home)
                repair.publish(home)
            finally:
                release.set()
            assert worker.result(timeout=15)
        assert wakes == [True, True]
        assert not repair.step(host, lambda scoped: scoped.owner_id == home.owner_id)
        assert not repair.step(host, pytest.fail)
    finally:
        unregister()
        unregister()
    repair.publish(home)
    assert wakes == [True, True]
    assert paths == [home.owner_memory_candidates_jsonl]
    assert paths[0].read_bytes() == b"original\n"


def test_incomplete_and_failed_owners_rotate_before_next_slice(host):
    owners = [_scoped(host, "local/" + name) for name in ("a", "b", "c")]
    for home in owners:
        repair.publish(home)
    seen = []

    def advance(home):
        seen.append(home.owner_id)
        if len(seen) == 1:
            return False
        if len(seen) == 2:
            raise OSError(errno.EIO, "single disk failure")
        return True

    assert repair.step(host, advance)
    with pytest.raises(OSError, match="single disk failure"):
        repair.step(host, advance)
    assert repair.step(host, advance)
    assert repair.step(host, advance)
    assert not repair.step(host, advance)
    assert seen == ["local/a", "local/b", "local/c", "local/a", "local/b"]


@pytest.mark.parametrize("bad", ["owner_removed", "provider_link", "source_link", "invalid_id"])
def test_unavailable_or_untrusted_owner_never_reaches_writer(host, bad):
    home = _scoped(host, "providers/test/users/bob")
    repair.publish(home)
    if bad == "owner_removed":
        shutil.rmtree(home.owner_home_dir)
    elif bad == "invalid_id":
        with projection.private_projection_connection(repair._database(home)) as db:
            db.execute("UPDATE demand SET owner_id='../elsewhere'")
    else:
        node = (host.root / "owners" / "providers") if bad == "provider_link" else home.owner_memory_candidates_jsonl
        alias = host.root / "other"
        node.rename(alias)
        node.symlink_to(alias, target_is_directory=bad == "provider_link")
    assert not repair.step(host, pytest.fail)
    assert not repair.step(host, pytest.fail)
    if bad == "owner_removed":
        assert not home.owner_home_dir.exists()


def test_new_process_resumes_owed_slice_after_claimant_exits(host):
    home = _scoped(host, "local/cold-owner")
    repair.publish(home)
    child = """import os, sys
from agent_py_agent.agent.memory_store import candidate_index_repair as repair
from agent_py_agent.agent.user_space.home_layout import home_paths
repair.step(home_paths(sys.argv[1]), lambda scoped: os._exit(23))
"""
    run = subprocess.run([sys.executable, "-c", child, str(host.root)], capture_output=True, timeout=30)
    assert run.returncode == 23, run.stderr
    owners = []
    assert not repair.step(host, lambda scoped: owners.append(scoped.owner_id) or True)
    assert owners == [home.owner_id]


def test_retry_after_permission_io_failure_preserves_debt(host, monkeypatch):
    home = _scoped(host, "local/bob")
    repair.publish(home)

    def denied(_):
        raise PermissionError(errno.EACCES, "transient source access denied")

    with monkeypatch.context() as patch:
        patch.setattr(repair, "_regular_file_stat", denied)
        with pytest.raises(PermissionError):
            repair.step(host, pytest.fail)
    seen = []
    assert not repair.step(host, lambda scoped: seen.append(scoped.owner_id) or True)
    assert seen == [home.owner_id]


def test_already_pending_reader_does_not_enter_projection_writer(host):
    home = _scoped(host, "local/bob")
    repair.publish(home)
    from agent_py_agent.agent.common.json_io import locked_json_path

    with locked_json_path(repair._database(host)), ThreadPoolExecutor(max_workers=1) as workers:
        workers.submit(repair.publish, home).result(timeout=10)


def test_unverified_directory_generation_preserves_owed_slice(host, monkeypatch):
    home = _scoped(host, "local/bob")
    repair.publish(home)

    def changed(*args, **kwargs):
        raise ValueError("projection parent identity or trust changed")

    with monkeypatch.context() as patch:
        patch.setattr(repair, "_projection_directory", changed)
        with pytest.raises(ValueError, match="identity"):
            repair.step(host, pytest.fail)
    seen = []
    assert not repair.step(host, lambda scoped: seen.append(scoped.owner_id) or True)
    assert seen == [home.owner_id]


@pytest.mark.parametrize("republish", [False, True])
def test_confirmed_bad_body_is_read_once_per_demand_without_delaying_healthy_owner(host, monkeypatch, republish):
    from agent_py_agent.agent.memory_store import candidates

    bad, healthy = [_scoped(host, "local/" + name) for name in ("bad", "good")]
    bad.owner_memory_candidates_jsonl.write_bytes(b'{"broken":\n')
    healthy.owner_memory_candidates_jsonl.write_bytes(b"")
    repair.publish(bad)
    repair.publish(healthy)
    entered, release = threading.Event(), threading.Event()
    reads, owners, errors = [], [], []
    parse = candidates._parse_candidate_line

    def counted(raw, *args, **kwargs):
        reads.append(raw)
        entered.set()
        assert release.wait(15)
        return parse(raw, *args, **kwargs)

    def advance(scoped):
        owners.append(scoped.owner_id)
        return candidates.CandidateService(scoped.owner_memory_candidates_jsonl).advance_read_index()

    monkeypatch.setattr(candidates, "_parse_candidate_line", counted)
    with ThreadPoolExecutor(max_workers=1) as workers:
        worker = workers.submit(repair.step, host, advance, on_corrupt=errors.append)
        try:
            assert entered.wait(15)
            if republish:
                repair.publish(bad)
        finally:
            release.set()
        assert worker.result(timeout=15)
    assert len(errors) == 1 and isinstance(errors[0], candidates.CandidateStoreCorruptError)
    assert repair.step(host, advance) is republish
    assert owners == [bad.owner_id, healthy.owner_id]
    if republish:
        with pytest.raises(candidates.CandidateStoreCorruptError):
            repair.step(host, advance)
    assert not repair.step(host, pytest.fail)
    assert len(reads) == 1 + int(republish)
    bad.owner_memory_candidates_jsonl.write_bytes(b"")
    repair.publish(bad)
    assert not repair.step(host, advance)


def test_real_legacy_reader_io_fault_retains_claim_for_same_owner(host, monkeypatch):
    from agent_py_agent.agent.memory_store import candidate_page_index, candidates

    home = _scoped(host, "local/needs-retry")
    repair.publish(home)
    owners = []

    def advance(scoped):
        owners.append(scoped.owner_id)
        return candidates.CandidateService(scoped.owner_memory_candidates_jsonl).advance_read_index()

    def denied(*args, **kwargs):
        raise PermissionError(errno.EACCES, "temporary source read refusal")

    with monkeypatch.context() as patch:
        patch.setattr(candidate_page_index, "_legacy_records", denied)
        with pytest.raises(PermissionError, match="source read refusal"):
            repair.step(host, advance)
    home.owner_memory_candidates_jsonl.write_bytes(b"")
    assert not repair.step(host, advance)
    assert owners == [home.owner_id, home.owner_id]
