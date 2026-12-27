"""两种 owner 的日维护共用同一条暂存回收路径。"""
import json
import os
import time
import uuid
from pathlib import Path

import pytest

from agent_py_agent.agent.capability.skill_proposals import SkillProposalService
from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import owner_maintenance, staging_cleanup
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.workflows.run_artifacts import RunArtifactBatch, RunOutTarget

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='需使用目录描述符')


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user('feishu', 'ou_daily')])
def home(tmp_path, request):
    base = ensure_my_agent_home(tmp_path / 'home')
    return home_paths_with_owner(base, ensure_owner_home(base.root, request.param))


def _abandoned(parent, *, skill=False, old=True):
    stage = parent / ('.staging-' + ('abc_1234' if skill else uuid.uuid4().hex))
    sub = stage / 'nested'
    sub.mkdir(parents=True)
    leaf = sub / 'work'
    leaf.write_text('draft')
    if old:
        for path in (stage, sub, leaf):
            os.utime(path, (1, 1))
    return stage


def _step(home):
    return home.owner_data_dir / 'workflow_runs' / 'run' / 'artifacts' / 'step'


def _daily(home, now):
    for _ in range(128):
        owner_maintenance.run_owner_retention_if_due(home, now=now)
        marker = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
        if not marker['maintenance_partial']:
            return
    pytest.fail('日维护未结清')


def test_daily_staging_only_under_original_owner(home, tmp_path):
    step = _step(home)
    abandoned = _abandoned(step)
    skill = _abandoned(home.owner_skill_proposals_dir, skill=True)
    recent = _abandoned(step, old=False)
    final = _abandoned(step / 'published')
    outside = _abandoned(tmp_path / 'other')
    alias = step / ('.staging-' + uuid.uuid4().hex)
    alias.symlink_to(outside)
    _daily(home, time.time())
    assert not abandoned.exists() and not skill.exists()
    assert alias.is_symlink() and all(item.exists() for item in (outside, final, recent))


def test_active_writers_keep_their_directories(home, tmp_path):
    root = home.owner_home_dir
    batch = RunArtifactBatch(RunOutTarget(root, 'run', 'step', 'attempt'), OwnerQuotaEnforcer(root, max_bytes=0))
    (tmp_path / 'run_out').mkdir()
    (tmp_path / 'run_out' / 'file').write_text('delivered')
    assert batch.stage(tmp_path, max_files=64, max_bytes=1024)
    with SkillProposalService(home)._locked():
        skill = _abandoned(home.owner_skill_proposals_dir, skill=True)
        _daily(home, time.time() + 2 * DAY_SECONDS)
        assert skill.is_dir()
    final, _ = batch.publish()
    assert (Path(final) / 'file').read_text() == 'delivered'


def _sweep(home, now, *, limit=128):
    prior = {}
    for _ in range(256):
        budget = RetentionScanBudget.default()
        budget.max_entries = limit
        report = owner_maintenance._advance_staging_cleanup(home, prior, now, budget)
        assert report['scanned'] <= limit
        assert not report['kept']
        if not report['pending']:
            return
        prior = json.loads(json.dumps(report))
    pytest.fail('暂存回收没有走完')


def test_directory_pages_only_for_changed_folders(home, monkeypatch):
    step, now = _step(home), time.time()
    step.mkdir(parents=True)
    pages = []
    page = owner_maintenance.directory_page

    def record(root, parts, *args, **kwargs):
        if not any(part.startswith('.staging-') for part in parts):
            pages.append(parts[-1])
        return page(root, parts, *args, **kwargs)

    monkeypatch.setattr(owner_maintenance, 'directory_page', record)
    start = 0
    for count in (1000, 10000):
        for i in range(start, count):
            (step / f'attempt-{i}').mkdir()
        start = count
        pages.clear()
        _sweep(home, now)
        assert pages.count('step') == count // 128 + 1
        pages.clear()
        _sweep(home, now + DAY_SECONDS)
        assert pages == []
    late = _abandoned(step, old=False)
    _sweep(home, now)
    assert set(pages) == {'step'} and late.is_dir()
    pages.clear()
    _sweep(home, now + 2 * DAY_SECONDS)
    assert not late.exists() and pages == []


def test_one_entry_pages_nested_recent_and_process_reuse(home):
    step, now = _step(home), time.time()
    stale = _abandoned(step)
    recent = _abandoned(step)
    (recent / 'nested' / 'work').touch()
    new = staging_cleanup.staging_name()
    reused = step / (new[:len('.staging-') + 40] + b'1'.hex())
    reused.mkdir()
    os.utime(reused, (1, 1))
    _sweep(home, now, limit=1)
    assert not stale.exists() and not reused.exists()
    assert (recent / 'nested' / 'work').read_text() == 'draft'
    _sweep(home, now + 2 * DAY_SECONDS, limit=1)
    assert not recent.exists()


def test_legal_hold_preserves_staging(home):
    stage = _abandoned(_step(home))
    policy = json.loads(home.owner_retention_json.read_text())
    home.owner_retention_json.write_text(json.dumps({**policy, 'legal_hold': True}))
    _daily(home, time.time())
    assert stage.exists()


def test_staging_access_failures_share_daily_warning(home, caplog, monkeypatch):
    stages = [_abandoned(_step(home)), _abandoned(home.owner_skill_proposals_dir, skill=True)]
    denied = []

    def refuse(access, root, parts, relative, page, budget, cutoff, result):
        denied.append(parts[-1])
        raise PermissionError("无法检查暂存内容")

    monkeypatch.setattr(staging_cleanup, '_retire', refuse)
    _daily(home, time.time())
    assert set(denied) == {path.name for path in stages}
    assert all(path.exists() for path in stages)
    lines = [r.message for r in caplog.records if "lane=staging_cleanup " in r.message]
    assert len(lines) == 1 and "PermissionError" in lines[0] and "无法检查暂存内容" in lines[0]
