"""人格版本覆盖须保留旧 inode，并使实际落盘字节进入 owner 配额。"""

import json
import os
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.capability import persona_version_ledger
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaEnforcer,
    owner_logical_usage_bytes,
)
from agent_py_agent.tests.test_persona_repository import _mutate, _repository


@pytest.fixture
def repo(tmp_path):
    repo = _repository(tmp_path / "owner")
    repo.quota_enforcer = OwnerQuotaEnforcer(repo.owner_home, max_bytes=1024 * 1024)
    return repo


@pytest.fixture
def failed_ledger_publication(repo, monkeypatch):
    transfer = persona_version_ledger.transfer

    def fail_stage_publish(src, dst, **kwargs):
        if dst == repo.versions_path and src.name == "versions.jsonl":
            raise OSError("version publish unavailable")
        return transfer(src, dst, **kwargs)

    @contextmanager
    def fail():
        with monkeypatch.context() as patch:
            patch.setattr(persona_version_ledger, "transfer", fail_stage_publish)
            yield

    return fail


def _assert_quota_matches_disk(repo):
    ledger = json.loads((repo.owner_home / ".owner-quota-ledger.json").read_bytes())
    assert ledger["dirty_since"] is None
    assert ledger["used_bytes"] == owner_logical_usage_bytes(repo.owner_home, exact=True)


def test_retained_version_inode_is_accounted_and_later_growth_admitted(repo):
    first = _mutate(repo, "user", "add", content="语言：中文", confirmed=True)
    with repo.versions_path.open("rb") as reader:
        old_bytes = reader.read()
        second = _mutate(repo, "user", "replace", content="语言：英文", confirmed=True,
                         entry_id=first["entry_id"], expected_sha256=first["sha256"])
        assert second["version"] == first["version"] + 1
        reader.seek(0)
        assert reader.read() == old_bytes
        assert repo.versions_path.read_bytes() != old_bytes
        captured = list(repo.versions_path.parent.glob(".persona-ledger-recovery-*/captured"))
        assert len(captured) == 1
        assert os.path.samestat(captured[0].stat(), os.fstat(reader.fileno()))

    _assert_quota_matches_disk(repo)
    third = _mutate(repo, "user", "add", content="反馈：请先写出结论", confirmed=True)
    assert third["version"] == second["version"] + 1
    _assert_quota_matches_disk(repo)


def test_failed_ledger_publication_accounts_withdrawn_version_snapshot(repo, failed_ledger_publication):
    first = _mutate(repo, "user", "add", content="语言：中文", confirmed=True)
    old_ledger = repo.versions_path.read_bytes()
    old_body = repo.path_for("user").read_bytes()
    with failed_ledger_publication():
        with pytest.raises(OSError, match="version publish unavailable"):
            _mutate(repo, "user", "replace", content="语言：英文", confirmed=True, entry_id=first["entry_id"])
    assert repo.path_for("user").read_bytes() == old_body
    assert repo.versions_path.read_bytes() == old_ledger
    captured = list(repo.backups_dir.rglob(".persona-recovery-*/captured"))
    assert len(captured) == 1
    assert "语言：英文" in captured[0].read_text(encoding="utf-8")
    _assert_quota_matches_disk(repo)
    next_version = _mutate(repo, "user", "add", content="反馈：请先写出结论", confirmed=True)
    assert next_version["version"] == first["version"] + 1
    _assert_quota_matches_disk(repo)


def test_failed_first_publication_accounts_withdrawn_body(repo, failed_ledger_publication):
    body = repo.path_for("user")
    body.unlink()
    with failed_ledger_publication(), pytest.raises(OSError, match="version publish unavailable"):
        _mutate(repo, "user", "add", content="语言：中文", confirmed=True)

    assert not body.exists()
    captured, = (body.parent / "persona").glob("agents-rollback-*/captured")
    assert "语言：中文" in captured.read_text(encoding="utf-8")
    _assert_quota_matches_disk(repo)
    assert _mutate(repo, "user", "add", content="语言：英文", confirmed=True)["changed"]
    _assert_quota_matches_disk(repo)
