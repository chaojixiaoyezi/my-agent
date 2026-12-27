"""下次暂存只收同一父目录的遗留物，删除和新写入沿用同一次配额准入。"""
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.skill_proposals import SkillProposalService
from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaAdmission, OwnerQuotaEnforcer
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.workflows.run_artifacts import RunArtifactBatch, RunOutTarget
from agent_py_agent.tests.test_skill_proposals import _record_lesson, seed_proposals_from_candidates

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='需使用目录描述符')


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user('feishu', 'ou_stage')])
def home(tmp_path, request):
    base = ensure_my_agent_home(tmp_path / 'home')
    path = tmp_path / 'run_out' / 'sub'
    path.mkdir(parents=True)
    (path / 'file').write_text('delivered')
    return home_paths_with_owner(base, ensure_owner_home(base.root, request.param))


def _parent(home):
    return home.owner_data_dir / 'workflow_runs' / 'run' / 'artifacts' / 'step'


def _stage(root, scratch, attempt, quota=0):
    batch = RunArtifactBatch(RunOutTarget(root, 'run', 'step', attempt), OwnerQuotaEnforcer(root, max_bytes=quota))
    assert batch.stage(scratch, max_files=64, max_bytes=1024)
    return batch


def _legacy(parent, name=None, *, recent=False):
    root = parent / ('.staging-' + (name or uuid.uuid4().hex))
    (root / 'sub').mkdir(parents=True)
    leaf = root / 'sub' / 'file'
    leaf.write_text('old')
    old = time.time() - DAY_SECONDS - 10
    for path in (root, leaf.parent, leaf):
        os.utime(path, (old, old))
    if recent:
        leaf.touch()
    return root


def _observe_quota(monkeypatch):
    deletes = []
    check = OwnerQuotaAdmission.check

    def record(admission, changes, **options):
        changes = tuple(changes)
        for change in changes:
            if change.final_size is None:
                deletes.append((change.path, change.path.stat().st_size, admission.enabled))
        return check(admission, changes, **options)

    monkeypatch.setattr(OwnerQuotaAdmission, 'check', record)
    return deletes


def test_hard_exit_then_stage_and_publish_same_step(home, tmp_path, monkeypatch):
    root = home.owner_home_dir
    script = """
import os, signal, sys
from pathlib import Path
from agent_py_agent.tests.test_staging_siblings import _stage
batch = _stage(Path(sys.argv[1]), Path(sys.argv[2]), 'lost', 1 << 30)
print(batch.staging_name, flush=True)
os.kill(os.getpid(), signal.SIGKILL)
"""
    child = subprocess.run([sys.executable, '-c', script, str(root), str(tmp_path)],
                           capture_output=True, text=True, timeout=60)
    assert child.returncode == -signal.SIGKILL, child.stderr
    abandoned = _parent(home) / child.stdout.strip()
    assert (abandoned / 'sub/file').read_text() == 'delivered'
    deletes = _observe_quota(monkeypatch)
    living = _stage(root, tmp_path, 'live', 1 << 30)
    assert not abandoned.exists()
    assert (abandoned / 'sub/file', 9, True) in deletes
    os.utime(_parent(home) / living.staging_name, (1, 1))
    orphan = _legacy(_parent(home))
    current = _stage(root, tmp_path, 'next', 1 << 30)
    assert (orphan / 'sub/file', 3, True) in deletes
    assert not orphan.exists()
    for batch in (current, living):
        final, _ = batch.publish()
        assert (Path(final) / 'sub/file').read_text() == 'delivered'


def test_links_recent_and_other_owners_are_left_alone(home, tmp_path, monkeypatch):
    parent = _parent(home)
    recent = _legacy(parent, recent=True)
    young = _legacy(parent)
    young.touch()
    other = _legacy(home.root / 'owners/providers/feishu/users/ou_other/data/workflow_runs/run/artifacts/step')
    untouched = _legacy(parent.parent / 'other-step')
    alias = parent / ('.staging-' + uuid.uuid4().hex)
    alias.symlink_to(other)
    nested = _legacy(parent)
    (nested / 'sub/link').symlink_to(other)
    os.utime(nested / 'sub', (1, 1))
    opened = []
    original = os.open

    def observe(path, flags, *args, **kwargs):
        fd = original(path, flags, *args, **kwargs)
        if any(os.path.samestat(os.fstat(fd), info) for info in forbidden):
            opened.append(path)
        return fd

    forbidden = [path.stat() for path in (other, other.parent, untouched, untouched.parent)]
    monkeypatch.setattr(os, 'open', observe)
    _stage(home.owner_home_dir, tmp_path, 'clean').publish()
    assert not opened
    assert alias.is_symlink() and (nested / 'sub/link').is_symlink()
    assert all((path / 'sub/file').is_file() for path in (young, recent, other, untouched, nested))


def test_cleanup_error_does_not_cancel_publication(home, tmp_path, monkeypatch, caplog):
    old = _legacy(_parent(home))
    remove = shutil.rmtree

    def deny(name, *, dir_fd):
        if name == old.name:
            raise PermissionError('暂存无权删除')
        remove(name, dir_fd=dir_fd)

    monkeypatch.setattr(shutil, 'rmtree', deny)
    _stage(home.owner_home_dir, tmp_path, 'success').publish()
    assert old.exists()
    assert sum('暂存无权删除' in r.message for r in caplog.records) == 1


def _listings(parent, monkeypatch):
    seen = []
    target = parent.stat()

    def observe(fn):
        def listing(path):
            info = os.fstat(path) if isinstance(path, int) else Path(path).stat()
            if os.path.samestat(target, info):
                seen.append(fn.__name__)
            return fn(path)
        return listing

    monkeypatch.setattr(os, 'scandir', observe(os.scandir))
    monkeypatch.setattr(os, 'listdir', observe(os.listdir))
    return seen


def test_skill_confirmation_lists_proposals_once_and_credits_deletes(home, monkeypatch):
    ctx = SimpleNamespace(home=home, candidates=CandidateService(home.owner_memory_candidates_jsonl),
                          service=SkillProposalService(home))
    proposal, = seed_proposals_from_candidates(ctx.service, _record_lesson(ctx))
    parent = home.owner_skill_proposals_dir
    old = _legacy(parent, 'abc_1234')
    young = _legacy(parent, 'def_5678', recent=True)
    seen = _listings(parent, monkeypatch)
    deletes = _observe_quota(monkeypatch)
    assert ctx.service.confirm(proposal.proposal_id, 1).ok
    assert len(seen) == 1
    assert young.exists() and not old.exists()
    assert any(path == old / 'sub/file' and size == 3 for path, size, _ in deletes)


def test_step_sibling_listing_count(home, tmp_path, monkeypatch):
    parent = _parent(home)
    parent.mkdir(parents=True)
    seen = _listings(parent, monkeypatch)
    start = 0
    for n in (1000, 10000):
        for i in range(start, n):
            (parent / str(i)).mkdir()
        start = n
        stale = _legacy(parent)
        seen.clear()
        _stage(home.owner_home_dir, tmp_path, f'current-{n}').publish()
        assert len(seen) == 1 and not stale.exists()
        assert (parent / str(n - 1)).is_dir()
