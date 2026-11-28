"""单进程人格事务的版本、竞争和补偿回归。"""
import os

import pytest

from agent_py_agent.agent.capability import persona_body_transaction as body
from agent_py_agent.agent.capability import persona_repository as repository_module
from agent_py_agent.agent.capability import persona_snapshot_transaction as snapshots
from agent_py_agent.agent.capability import persona_version_ledger as ledger
from agent_py_agent.agent.capability.persona_repository import (
    PersonaBatchMutationRequest,
    PersonaConflictError,
    PersonaMutationRequest,
    PersonaRepository,
)
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer


def persona(root, target="user", *, existed=True, quota=0):
    root.mkdir(parents=True, exist_ok=True)
    if existed:
        (root / (target.upper() + ".md")).write_text("# 原始人格\n", encoding="utf-8")
    enforcer = OwnerQuotaEnforcer(root, max_bytes=quota)
    return PersonaRepository(
        owner_home=root,
        soul_path=root / "SOUL.md",
        user_path=root / "USER.md",
        agents_path=root / "AGENTS.md",
        quota_enforcer=enforcer,
    )


def add(repo, target="user", content="偏好：先核事实", **kwargs):
    return repo.mutate(
        PersonaMutationRequest(
            target=target,
            action="add",
            content=content,
            confirmed=True,
            source_quote="请保存此偏好",
            **kwargs,
        )
    )


@pytest.mark.parametrize("target", ["user", "soul"])
def test_original_single_batch_cas_baseline_external_preimage_rollback(tmp_path, target):
    repo = persona(tmp_path / "owner", target)
    first = add(repo, target)
    batch = repo.mutate_batch(
        PersonaBatchMutationRequest(
            target,
            (
                PersonaMutationRequest(
                    target,
                    "replace",
                    content="偏好：新值",
                    entry_id=first["entry_id"],
                    confirmed=True,
                ),
                PersonaMutationRequest(target, "add", content="语言：中文", confirmed=True),
            ),
            expected_sha256=first["sha256"],
        )
    )
    assert batch["version"] == 2
    before = repo.path_for(target).read_bytes()
    with pytest.raises(PersonaConflictError):
        add(repo, target, expected_sha256=first["sha256"])
    assert repo.path_for(target).read_bytes() == before
    with pytest.raises(PersonaConflictError):
        repo.mutate_batch(
            PersonaBatchMutationRequest(
                target,
                (PersonaMutationRequest(target, "add", content="stale", confirmed=True),),
                expected_versions_tail="stale",
            )
        )
    rolled = repo.mutate(
        PersonaMutationRequest(target, "rollback", rollback_version=1, confirmed=True)
    )
    assert rolled["version"] == 3
    assert "先核事实" in repo.path_for(target).read_text()
    repo.path_for(target).write_bytes(b"# manual CRLF\r\n")
    add(repo, target, content="手工后事实")
    assert any(
        p.read_bytes() == b"# manual CRLF\r\n"
        for p in (repo.backups_dir / target / "preimages").glob("*.md")
    )
    assert len(repo.history(target)) == 5


@pytest.mark.parametrize("existed", [False, True])
def test_ordinary_stage_failure_original_compensation_restores_body(tmp_path, monkeypatch, existed):
    repo = persona(tmp_path / "owner", existed=existed)
    original = repo.path_for("user").read_bytes() if existed else None

    def failed(*args):
        raise OSError("ordinary stage disk failed")

    monkeypatch.setattr(repository_module, "append_private_jsonl_records", failed)
    with pytest.raises(OSError):
        add(repo)
    assert (
        repo.path_for("user").read_bytes() if repo.path_for("user").exists() else None
    ) == original
    assert not repo.versions_path.exists()
    assert not list((repo.backups_dir / "user").glob("00000001-*.md"))


def test_published_ordinary_failure_keeps_original_body_and_ledger(tmp_path, monkeypatch):
    repo = persona(tmp_path / "owner")
    remove = ledger.remove_private

    def failed(path, **kwargs):
        if path.name == "versions.jsonl":
            raise OSError("ordinary cleanup failure after link")
        return remove(path, **kwargs)

    monkeypatch.setattr(ledger, "remove_private", failed)
    with pytest.raises(ledger.PersonaLedgerPublishedError):
        add(repo)
    assert "先核事实" in repo.path_for("user").read_text()
    assert repo.versions_path.exists()


def test_snapshot_conflict_keeps_external_identity(tmp_path):
    path = tmp_path / "snapshot.md"
    path.write_bytes(b"external")
    with pytest.raises(OSError, match="CONFLICT"):
        snapshots.write_version_snapshot(path, "different")
    assert path.read_bytes() == b"external"


def test_body_identity_conflict_never_overwrites_external_file(tmp_path, monkeypatch):
    repo = persona(tmp_path / "owner")
    verify = repository_module._verify_persona_commit

    def replace_before_validate(writer, created):
        external = repo.owner_home / "external"
        external.write_bytes(b"external exact owner data")
        os.replace(external, repo.path_for("user"))
        return verify(writer, created)

    monkeypatch.setattr(repository_module, "_verify_persona_commit", replace_before_validate)
    with pytest.raises(OSError):
        add(repo)
    assert repo.path_for("user").read_bytes() == b"external exact owner data"
    assert not repo.versions_path.exists()


def test_exclusive_ledger_link_never_adopts_external_ledger(tmp_path, monkeypatch):
    repo = persona(tmp_path / "owner")
    transfer = ledger.transfer

    def occupy_before_link(source, destination, **kwargs):
        if source.name == "versions.jsonl" and destination == repo.versions_path:
            destination.write_bytes(b"external ledger must survive")
        return transfer(source, destination, **kwargs)

    monkeypatch.setattr(ledger, "transfer", occupy_before_link)
    with pytest.raises(OSError):
        add(repo)
    assert repo.versions_path.read_bytes() == b"external ledger must survive"
    assert repo.path_for("user").read_text() == "# 原始人格\n"


def test_short_body_write_uses_original_conditional_restore_inside_leaf(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability import agents_source_files as files

    repo = persona(tmp_path / "owner")
    before = repo.path_for("user").read_bytes()
    once = files._write_once
    calls = []
    target = []
    replace = body.replace_descriptor_text

    def track(descriptor, *args):
        target.append(descriptor)
        return replace(descriptor, *args)

    monkeypatch.setattr(body, "replace_descriptor_text", track)

    def partial(descriptor, raw):
        if not target or descriptor != target[-1]:
            return once(descriptor, raw)
        calls.append(True)
        if len(calls) == 1:
            return once(descriptor, raw[: len(before) + 3])
        if len(calls) == 2:
            raise OSError("actual partial OS write")
        return once(descriptor, raw)

    monkeypatch.setattr(files, "_write_once", partial)
    with pytest.raises(OSError):
        add(repo)
    assert len(calls) >= 3 and repo.path_for("user").read_bytes() == before
    assert not repo.versions_path.exists()
