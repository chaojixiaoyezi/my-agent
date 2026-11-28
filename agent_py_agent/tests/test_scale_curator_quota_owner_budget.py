"""策展运行账的读取只访问目标 owner 和指定的日期分片。"""
import os

import pytest

from agent_py_agent.agent.memory_store.curator_run_log import CuratorRunLog
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    resolve_owner_home,
)


def _append_run(home, owner, run_id, *, finished='2026-11-03T23:59:59+00:00', status='succeeded'):
    from agent_py_agent.agent.memory_store.curator_run_log import CuratorRunLog, CuratorRunRecord
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home

    ensure_owner_home(home, owner)
    directory = resolve_owner_home(home, owner).home_dir / 'memory' / 'curator' / 'runs'
    return CuratorRunLog(directory).append(CuratorRunRecord(
        run_id=run_id, lease_id='original-lease', status=status, reason='admin',
        provider='fixture', model='fixture', started_at=finished, finished_at=finished))


@pytest.mark.parametrize('registered', [5, 100, 1000])
def test_owner_audit_does_not_visit_unrelated_owner_histories(tmp_path, monkeypatch, registered):
    target = OwnerIdentity.provider_user('feishu', 'target')
    other = OwnerIdentity.provider_user('feishu', 'other')
    for number in range(registered - 2):
        owner = OwnerIdentity.provider_user('feishu', f'inactive-{number}')
        resolve_owner_home(tmp_path, owner).home_dir.mkdir(parents=True)
    for owner, status in [(target, 'failed'), (other, 'succeeded')]:
        _append_run(tmp_path, owner, 'memory-curator-run-shared', status=status)
    walks = []
    original = os.scandir
    owners_root = tmp_path / 'owners'

    def counted(path):
        if path == owners_root or str(path).endswith('/users'):
            walks.append(path)
        return original(path)

    monkeypatch.setattr(os, 'scandir', counted)
    for owner, status in [(target, 'failed'), (other, 'succeeded')]:
        directory = resolve_owner_home(tmp_path, owner).home_dir / 'memory/curator/runs'
        records = CuratorRunLog(directory).list()
        assert [(row.run_id, row.status) for row in records] == [('memory-curator-run-shared', status)]
    assert walks == []
