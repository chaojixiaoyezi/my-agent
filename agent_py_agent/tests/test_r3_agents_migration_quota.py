"""迁移快照及进度记录按实际落盘字节计费，拒绝时保留已写恢复材料。"""
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.memory_store.agents_migration import AgentsCleanupError
from agent_py_agent.agent.memory_store.curator_state import MemoryCuratorStateStore
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaEnforcer,
    OwnerQuotaExceeded,
    owner_logical_usage_bytes,
)
from agent_py_agent.tests.test_agents_cleanup_review33 import _apply, _setup


def test_snapshot_quota_refusal_keeps_partial_then_retry_accounts_full_migration(tmp_path):
    env = _setup(tmp_path)
    repo = env.service.persona
    root = repo.owner_home
    # 租约有独立的状态写入；本用例用真实的另一个临时状态库，单独核对迁移导致的磁盘增长。
    env.store = MemoryCuratorStateStore(tmp_path / "lease" / "state.json")
    archive = repo.backups_dir / "retained-user-backup.md"
    archive.write_bytes(b"history\n" * 32768)
    original = repo.path_for("agents").read_bytes()
    initial = owner_logical_usage_bytes(root, exact=True)
    repo.quota_enforcer = OwnerQuotaEnforcer(root, max_bytes=initial + archive.stat().st_size // 2)
    directory = root / "persona" / "migrations" / "agents-migration-review33"
    with pytest.raises(OwnerQuotaExceeded) as refused:
        _apply(env)

    assert refused.value.projection.projected_bytes > refused.value.projection.max_bytes
    assert repo.path_for("agents").read_bytes() == original
    assert (directory / "snapshot" / "agents.md").read_bytes() == original
    assert not (directory / "snapshot" / "backups" / archive.name).exists()
    assert not (directory / "snapshot.json").exists()
    assert json.loads((directory / "record.json").read_bytes())["status"] == "in_progress"
    ledger = json.loads((root / ".owner-quota-ledger.json").read_bytes())
    assert ledger["dirty_since"] is None
    assert ledger["used_bytes"] == owner_logical_usage_bytes(root, exact=True)

    repo.quota_enforcer = OwnerQuotaEnforcer(root, max_bytes=initial + archive.stat().st_size * 2)
    report = _apply(env)
    assert report["status"] == "completed" and report["removed_count"] == 1
    assert (directory / "snapshot" / "backups" / archive.name).read_bytes() == archive.read_bytes()
    assert json.loads((directory / "record.json").read_bytes())["status"] == "completed"
    assert (directory / "archive.jsonl").stat().st_size > 0
    ledger = json.loads((root / ".owner-quota-ledger.json").read_bytes())
    assert ledger["dirty_since"] is None
    assert ledger["used_bytes"] == owner_logical_usage_bytes(root, exact=True)


def test_rejected_plan_without_record_creates_no_migration_directory(tmp_path):
    env = _setup(tmp_path)
    repo = env.service.persona
    repo.quota_enforcer = OwnerQuotaEnforcer(repo.owner_home, max_bytes=2**20)
    env.request = replace(env.request, plan_digest="stale-plan")
    with pytest.raises(AgentsCleanupError) as stale:
        _apply(env)
    assert stale.value.reason_code == "AGENTS_CLEANUP_PLAN_STALE"
    assert not (repo.owner_home / "persona" / "migrations" / "agents-migration-review33").exists()


def test_torn_archive_refuses_backup_peak_before_truncation_and_retries(tmp_path):
    from agent_py_agent.agent.memory_store import agents_migration as migration

    directory = tmp_path / "persona" / "migrations" / "agents-migration-crash"
    directory.mkdir(parents=True)
    archive = directory / "archive.jsonl"
    intact = b'{"entry_id":"old-entry"}\n'
    tail = b'{"entry_id":"' + b"x" * 131072
    archive.write_bytes(intact + tail)
    target = [{"entry_id": "next-entry", "content": "确认迁移后再继续", "version": 2}]
    initial = owner_logical_usage_bytes(tmp_path, exact=True)
    # 小记录本身仍放得下，但在备份残尾和截短原档之间会同时有两份残尾。
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=initial + 4096)
    with pytest.raises(OwnerQuotaExceeded), migration._migration_quota(quota):
        migration._archive_planned(directory, target, None, {})

    assert archive.read_bytes() == intact + tail
    assert not list(directory.glob(".archive.jsonl.torn-*"))
    quota = OwnerQuotaEnforcer(tmp_path, max_bytes=initial + 2 * len(tail))
    with migration._migration_quota(quota):
        assert migration._archive_planned(directory, target, None, {}) == 1
    backup, = directory.glob(".archive.jsonl.torn-*")
    assert backup.read_bytes() == tail
    assert [json.loads(line)["entry_id"] for line in archive.read_bytes().splitlines()] == ["old-entry", "next-entry"]
    ledger = json.loads((tmp_path / ".owner-quota-ledger.json").read_bytes())
    assert ledger["dirty_since"] is None and ledger["used_bytes"] == owner_logical_usage_bytes(tmp_path, exact=True)
