"""Synthetic migration snapshots, old-runtime layout, and background retirement."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.daily import DailyMemoryStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.memory_store.lessons import LessonRepository
from agent_py_agent.agent.memory_store.migration import MemoryMigrationService
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


def runtime(root, provider=False):
    base = ensure_my_agent_home(root)
    home = home_paths_with_owner(base, ensure_owner_home(root, OwnerIdentity.provider_user("feishu", "test-pack"))) if provider else base
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    long_term = JsonlMemory(home.owner_memory_long_term_jsonl, ops_path=home.owner_memory_ops_jsonl,
                            candidate_service=candidates)
    migration = MemoryMigrationService(home_paths=home, candidates=candidates, long_term=long_term,
        daily=DailyMemoryStore(home.owner_memory_daily_dir),
        lessons=LessonRepository(home.owner_memory_lessons_dir, home.owner_memory_routing_index_md))
    return base, home, migration


@pytest.mark.parametrize("provider", [False, True])
def test_fresh_owner_no_backup(tmp_path, provider):
    _base, _home, migration = runtime(tmp_path, provider)
    assert not migration.plan().findings
    result = migration.apply()
    assert result.ok and result.applied
    assert result.backup_dir == "" and not migration.backups_root.exists()
    assert json.loads(migration.marker_path.read_text())["backup_dir"] == ""
    assert migration.plan().already_current and migration.apply().already_current


def legacy(migration):
    migration.home.owner_memory_md.write_text("Synthetic prior navigation")
    result = migration.apply()
    assert result.ok and result.applied and result.findings
    folder = Path(result.backup_dir)
    assert (folder / "owner" / "memory.md").read_text() == "Synthetic prior navigation"
    return folder


def advance(home, now, count=40, config=None):
    from agent_py_agent.cli.gateway_loops import _GatewayOwnerMaintenanceController as Controller
    controller = Controller.__new__(Controller)
    controller._base_home = home
    controller._base_agent = SimpleNamespace(config=config)
    for offset in range(count):
        controller._advance_global_index_compaction(now + offset * 60)


def test_completed_backup_is_packed_losslessly_and_recoverable(tmp_path):
    base, _home, migration = runtime(tmp_path, True)
    folder = legacy(migration)
    archive = folder.with_suffix(".mbak")
    (folder / "empty-dir").mkdir()
    (folder / "binary").write_bytes(bytes(range(256))*1200)
    expected = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    advance(base, time.time() + 90_000)
    assert not folder.exists() and archive.is_file()
    assert archive.stat().st_mode & 0o777 == 0o600
    assert (base.global_index_dir / "compaction_lane.json").stat().st_mode & 0o777 == 0o600
    from agent_py_agent.agent.memory_store.migration import open_migration_backup_database
    from agent_py_agent.agent.memory_store.migration_backup_pack import restore_pending_pack
    marker = json.loads(migration.marker_path.read_text())
    journal = {"status":"prepared", "schema_version":"my-agent.memory-migration-journal.v1", "owner_home": str(migration.owner_home), "run_id": marker["run_id"], "backup_dir": str(folder),
               "backup_manifest_sha256": __import__("hashlib").sha256(expected["manifest.json"]).hexdigest()}
    restore_pending_pack(base.root, migration.owner_home, journal, open_archive=open_migration_backup_database)
    assert {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()} == expected
    assert (folder / "empty-dir").is_dir()
    assert all(p.stat().st_mode & 0o777 == (0o700 if p.is_dir() else 0o600) for p in [folder, *folder.rglob("*")])


@pytest.mark.parametrize("keep", ["young", "pending", "unreadable", "symlink", "no_marker"])
def test_noneligible_entries_and_unrelated_backups_are_kept(tmp_path, keep):
    base, _home, migration = runtime(tmp_path)
    original = legacy(migration)
    folder = original
    now = time.time() + 90_000
    if keep == "young":
        now = time.time() - 3500
    elif keep == "pending":
        migration.journal_path.write_text(json.dumps({"backup_dir": str(folder)}))
    elif keep == "unreadable":
        (folder / "manifest.json").write_text("not a manifest")
    elif keep == "symlink":
        outside = tmp_path / "unrelated"
        folder.rename(outside)
        folder.symlink_to(outside, target_is_directory=True)
    elif keep == "no_marker":
        migration.marker_path.unlink()
    other = base.system_backups_dir / "backup_unrelated"
    other.mkdir()
    (other / "manifest.json").write_text("{}")
    advance(base, now)
    assert folder.is_dir() and (folder / "manifest.json").exists()
    assert (other / "manifest.json").read_text() == "{}"
    assert not folder.with_suffix(".mbak").exists()


def test_restart_and_newer_marker_for_same_owner(tmp_path):
    base, _home, migration = runtime(tmp_path)
    first = legacy(migration)
    migration.marker_path.unlink()
    second = legacy(migration)
    config = SimpleNamespace(retention_scan_slice_entries=2)
    # Each call starts a fresh controller; its only durable continuation is the on-disk cursor.
    start = time.time() + 100_000
    for tick in range(400):
        advance(base, start + tick * 60, 1, config)
        if {p.name for p in migration.backups_root.iterdir()} == {p.name + ".mbak" for p in (first, second)}:
            break
    assert not first.exists() and not second.exists()
    assert {p.name for p in migration.backups_root.iterdir()} == {p.name + ".mbak" for p in (first, second)}
    saved = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in migration.backups_root.iterdir()}
    advance(base, start + 200_000)
    assert saved == {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in migration.backups_root.iterdir()}


def test_existing_pending_journal_elsewhere_keeps_original(tmp_path):
    base, _home, migration = runtime(tmp_path)
    _, _, other = runtime(tmp_path, True)
    folder = legacy(migration)
    other.journal_path.write_text(json.dumps({"backup_dir": str(folder)}))
    advance(base, time.time() + 90_000)
    assert folder.is_dir()
    assert not folder.with_suffix(".mbak").exists()


def test_prepared_journal_restores_pack_before_recovery(tmp_path):
    base, _home, migration = runtime(tmp_path)
    original = migration._discard_journal
    migration._discard_journal = lambda: None
    folder = legacy(migration)
    saved = migration.journal_path.read_bytes()
    migration._discard_journal = original
    original()
    advance(base, time.time() + 90_000)
    assert not folder.exists()
    # A restored older owner snapshot can carry the correct journal, even though the
    # independently retained system backup has since been packed.
    migration.journal_path.write_bytes(saved)
    result = migration.apply()
    assert result.ok and result.already_current
    assert (folder / "manifest.json").is_file() and not migration.journal_path.exists()


def test_noop_marker_failure_does_not_publish_backup_or_journal(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store import migration as mod

    _base, _home, migration = runtime(tmp_path)
    original = mod.write_json_file_atomic

    def fail_marker(path, *args, **kwargs):
        if path == migration.marker_path:
            raise OSError("synthetic unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(mod, "write_json_file_atomic", fail_marker)
    assert not migration.apply().ok
    assert not migration.backups_root.exists() and not migration.journal_path.exists()
    monkeypatch.setattr(mod, "write_json_file_atomic", original)
    assert migration.apply().ok and migration.plan().already_current


def test_ownerless_or_ambiguous_manifest_never_grants_retirement(tmp_path):
    base, home, migration = runtime(tmp_path, True)
    folder = legacy(migration)
    manifest = folder / "manifest.json"
    doc = json.loads(manifest.read_text())
    for row in doc["files"]:
        if row["source"] == str(home.owner_memory_md):
            row["source"] = str(base.owner_memory_md)
    manifest.write_text(json.dumps(doc))
    advance(base, time.time()+90_000)
    assert folder.is_dir() and not folder.with_suffix(".mbak").exists()


def test_foreign_uid_metadata_is_not_a_managed_backup():
    import stat

    from agent_py_agent.agent.memory_store.migration_backup_archive import checked

    suspect = SimpleNamespace(st_uid=os.geteuid()+1, st_mode=stat.S_IFDIR | 0o700)
    with pytest.raises(ValueError, match="UNVERIFIED"):
        checked(suspect)


def test_stopped_handoff_materializes_only_the_journal_bound_pack(tmp_path):
    from agent_py_agent.agent.user_space.storage_handoff import restore_memory_migration_backups

    base, _home, migration = runtime(tmp_path)
    _, _, peer = runtime(tmp_path, True)
    unrelated = legacy(peer)
    discard = migration._discard_journal
    migration._discard_journal = lambda: None
    folder = legacy(migration)
    pending = migration.journal_path.read_bytes()
    migration._discard_journal = discard
    discard()
    advance(base, time.time()+90_000, count=90)
    assert not folder.exists() and not unrelated.exists()
    migration.journal_path.write_bytes(pending)
    calls = []
    restore_memory_migration_backups((base.root,), lambda: calls.append(True))
    assert calls and folder.is_dir() and migration.apply().already_current
    assert not unrelated.exists() and unrelated.with_suffix(".mbak").is_file()


def test_restart_after_archive_rename_before_cursor_save(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store import migration_backup_archive as archive

    base, _home, migration = runtime(tmp_path)
    folder = legacy(migration)
    packed = folder.with_suffix(".mbak")
    now = time.time()+90_000
    rename = archive.renamed

    def interrupt_once(fd, origin, destination):
        rename(fd, origin, destination)
        if origin.endswith(".part") and destination == packed.name:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(archive, "renamed", interrupt_once)
        with pytest.raises(KeyboardInterrupt):
            advance(base, now, count=100)
    assert folder.is_dir() and packed.is_file()
    advance(base, now+6000, count=100)
    assert list(folder.parent.iterdir()) == [packed]


@pytest.mark.parametrize("changed", [False, True], ids=["equal-source", "different-source"])
def test_journal_restore_during_retirement_keeps_verified_stock(tmp_path, monkeypatch, changed):
    from agent_py_agent.agent.memory_store import migration_backup_archive as archive

    base, _home, migration = runtime(tmp_path)
    discard = migration._discard_journal
    migration._discard_journal = lambda: None
    folder = legacy(migration)
    saved = migration.journal_path.read_bytes()
    migration._discard_journal = discard
    discard()
    packed = folder.with_suffix(".mbak")
    now = time.time()+90_000

    def pause_before_unlinks(db, root, aside, start, budget):
        budget.charge(entries=budget.max_entries)
        return db.execute("SELECT max(id) FROM members").fetchone()[0]

    with monkeypatch.context() as patch:
        patch.setattr(archive, "retire", pause_before_unlinks)
        for i in range(40):
            advance(base, now+i*60, count=1)
            if packed.is_file() and not folder.exists():
                break
        assert packed.is_file() and not folder.exists()
        migration.journal_path.write_bytes(saved)
        assert migration.apply().already_current
    restored = folder / "owner/memory.md"
    archived_bytes = packed.read_bytes()
    assert restored.read_text() == "Synthetic prior navigation"
    if changed:
        restored.write_text("Different prior navigation")
    advance(base, now+200_000, count=180)
    assert packed.read_bytes() == archived_bytes
    if changed:
        assert restored.read_text() == "Different prior navigation"
    else:
        assert not folder.exists()
    assert set(folder.parent.iterdir()) == ({packed, folder} if changed else {packed})


def test_older_marker_does_not_prove_a_newer_abandoned_run(tmp_path):
    base, _home, migration = runtime(tmp_path)
    first = legacy(migration)
    complete = migration.marker_path.read_bytes()
    migration.marker_path.unlink()
    newer = legacy(migration)
    migration.marker_path.write_bytes(complete)
    advance(base, time.time()+90_000, count=120)
    assert first.with_suffix(".mbak").is_file() and not first.exists()
    assert newer.is_dir() and not newer.with_suffix(".mbak").exists()
