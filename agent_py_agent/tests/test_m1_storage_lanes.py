"""合成 home；不启动监听器，只让两条真实存储车道在测试时钟上轮转。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import store_io
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.local_storage import cold_segment_engine, shadow_rebuild
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.runtime_db import operation_index_maintenance, schema, tool_result_blobs
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import automatic_storage_upgrade as upgrade
from agent_py_agent.agent.user_space import storage_lane_proof, storage_lanes
from agent_py_agent.agent.user_space import storage_migration as migration
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.models import GatewayRunContext

# 归档车道看过一个人后，一小时内不再为他从头看（test_fc_storage_lane_revisit 钉住这条）。
_NEXT_LOOK_SECONDS = gateway_loops._OWNER_STORAGE_REVISIT_SECONDS + 61


class _Clock:
    """只在指定的车道模块推进时间；真实文件时间、SQLite 和 pytest 的时钟不变。"""

    def __init__(self):
        self.epoch = time.time()
        self.offset = 0.0

    def monotonic(self):
        return self.offset

    def time(self):
        return self.epoch + self.offset

    def sleep(self, delay):
        self.offset += delay


def _store(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE events(event_id TEXT)")
        db.commit()
    return path


class _Lanes:
    def __init__(self, root, monkeypatch, owners=2):
        self.clock = _Clock()
        self.home = home_paths(root)
        self.ids = [OwnerIdentity.local_main(), *(
            OwnerIdentity.provider_user("feishu", f"synthetic-{n:04d}") for n in range(1, owners)
        )]
        self.homes = [resolve_owner_home_location(root, key).owner_home_dir for key in self.ids]
        self.stores = [_store(owner / "data/local_store/local.db") for owner in self.homes]
        self.registry = ActiveOwnerRegistry(max_owners=64)
        config = AgentConfig(storage_migration_cpu_budget_percent=100, owner_maintenance_scan_interval_seconds=60,
                             retention_scan_slice_entries=128, retention_scan_slice_ms=75,
                             runtime_db_operation_index_budget_ms=50, local_store_shadow_rebuild_budget_seconds=1)
        self.agent = SimpleNamespace(config=config, home_paths=self.home, _active_owner_registry=self.registry)
        self.context = GatewayRunContext(agent=self.agent, paths=gateway_paths_from_root(root / "gw"),
                                         config_path=root / "agent.yaml")
        object.__setattr__(self.context, "cold_start_ready_event", SimpleNamespace(is_set=lambda: True))
        self.visits = Counter()
        self.prunes = Counter()
        self.domains = Counter()
        budget = migration.storage_migration_slice_budget(config)
        # 只给建库预热留足真实 I/O 时间；tick 中仍是 75ms / 128 条。
        for owner in self.homes:
            for _ in range(3 * len(migration.DOMAIN_ORDER)):
                migration.run_storage_migration_slice(owner, **{**budget, "slice_seconds": 30})
        # 预算的生成与消费必须同钟。日审只改变票据年龄，不能同时触发自然日切桶。
        for module in (upgrade, storage_lane_proof, gateway_loops, storage_lanes, shadow_rebuild,
                       operation_index_maintenance, tool_result_blobs, store_io, cold_segment_engine):
            monkeypatch.setattr(module, "time", self.clock)
        monkeypatch.setattr(gateway_loops, "_calendar_time_ns", lambda: int(self.clock.epoch * 1_000_000_000))
        self.restart()
        step = upgrade.AutomaticStorageUpgrade._advance_owner
        original = migration.run_storage_migration_slice
        prune = shadow_rebuild.prune_expired_shadow_backups

        def advance(worker, owner, idle):
            result = step(worker, owner, idle)
            if result:
                self.visits[owner] += 1
            return result

        def observe(owner, **options):
            self.domains[owner] += 1
            return original(owner, **options)

        def expiration(db, **options):
            self.prunes[db] += 1
            return prune(db, **options)

        monkeypatch.setattr(upgrade.AutomaticStorageUpgrade, "_advance_owner", advance)
        monkeypatch.setattr(migration, "run_storage_migration_slice", observe)
        monkeypatch.setattr(shadow_rebuild, "prune_expired_shadow_backups", expiration)

    def restart(self):
        self.worker = upgrade.AutomaticStorageUpgrade(self.agent, self.home.owners_dir, self.home.owner_home_dir, 60)
        self.controller = gateway_loops._GatewayStorageMigrationController(self.context)

    def run(self, seconds=61):
        self.clock.offset += seconds
        self.visits.clear()
        self.prunes.clear()
        self.domains.clear()
        delays = []

        def wait(delay):
            delays.append(delay)
            assert len(delays) <= 2 * len(self.ids) + 20
            return delay >= 60

        self.worker.run(SimpleNamespace(wait=wait, is_set=lambda: bool(delays and delays[-1] >= 60)))
        for _ in range(40 * len(self.ids) + 50):
            if not self.controller.tick():
                break
        else:
            pytest.fail("迁移没有交还时间片")

    def warm(self):
        self.run()
        assert set(self.visits) == set(self.domains) == set(self.homes)
        self.run()
        self.run()
        assert not self.visits and not self.domains


@pytest.mark.parametrize("index", [0, 1], ids=["local", "feishu"])
def test_quiet_restart_and_changed_sources_only(tmp_path, monkeypatch, index):
    lanes = _Lanes(tmp_path, monkeypatch)
    owner = lanes.homes[index]
    lanes.warm()
    lanes.restart()
    lanes.run()
    assert not lanes.visits and not lanes.domains
    new = _store(owner / "workspace/runtime/workspaces/other/local_store/local.db")
    lanes.run()
    assert not lanes.visits  # 刚看过的人，一小时内不因为库变了就重看
    lanes.run(_NEXT_LOOK_SECONDS)
    assert lanes.visits == {owner: 1} and lanes.prunes[new] == 1
    assert not lanes.domains
    lanes.run()
    assert not lanes.visits
    (owner / "runtime.db-wal").touch()
    lanes.registry.record(lanes.ids[index])
    lanes.run(_NEXT_LOOK_SECONDS)
    assert lanes.visits == {owner: 1}
    assert lanes.domains == {owner: len(migration.DOMAIN_ORDER)}


@pytest.mark.parametrize("index", [0, 1], ids=["local", "feishu"])
def test_legacy_arrival_in_existing_shard_reaches_real_compactor(tmp_path, monkeypatch, index):
    lanes = _Lanes(tmp_path, monkeypatch)
    owner = lanes.homes[index]
    data = json.dumps({"output": "synthetic"}).encode()
    digest = hashlib.sha256(data).hexdigest()
    path = owner.joinpath(*tool_result_blobs.legacy_parts(digest))
    path.parent.mkdir(parents=True)
    lanes.warm()
    lanes.restart()
    lanes.run()
    assert not lanes.domains
    path.write_bytes(data)
    lanes.run(_NEXT_LOOK_SECONDS)
    assert lanes.domains == {owner: len(migration.DOMAIN_ORDER)}
    db = owner.joinpath(*tool_result_blobs.SEGMENTS, "index.sqlite3")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM blobs WHERE sha256=?", (digest,)).fetchone()[0] == 1
    assert path.is_file()  # 完结凭据不能提前结束冷静期或代替删除授权。
    lanes.run()
    assert not lanes.domains


def test_release_version_invalidates_once_and_damaged_proof_recovers(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch)
    lanes.warm()
    monkeypatch.setattr(schema, "RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION", schema.RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION + 1)
    lanes.run(_NEXT_LOOK_SECONDS)
    assert set(lanes.visits) == set(lanes.domains) == set(lanes.homes)
    lanes.run()
    assert not lanes.visits and not lanes.domains
    for lane in ("upgrade", "migration"):
        proof = lanes.homes[0] / "data/storage-migration" / f"{lane}-idle.json"
        assert proof.is_file()
        proof.write_text('{"schema":')
    lanes.restart()
    lanes.run()
    assert set(lanes.visits) == set(lanes.domains) == {lanes.homes[0]}


def test_backup_deadline_is_independent_of_audit_and_activity(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch, owners=9)
    store = lanes.stores[-1]
    backup = store.with_name(store.name + ".bak-1-" + "a" * 32)
    backup.write_bytes(store.read_bytes())
    backup.chmod(0o600)
    mtime = lanes.clock.time() - shadow_rebuild.SHADOW_REBUILD_BACKUP_RETENTION_DAYS * 86400 + 400
    os.utime(backup, (mtime, mtime))
    lanes.warm()
    lanes.restart()
    lanes.run()
    assert backup.is_file() and not lanes.visits
    lanes.run(seconds=200)
    assert not backup.exists() and lanes.visits == {lanes.homes[-1]: 1}
    lanes.run()
    assert not lanes.visits


def test_busy_deferred_and_skipped_slices_never_sign_off(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch, owners=9)
    owner = lanes.homes[-1]
    original = operation_index_maintenance.advance_owner_operation_created_index
    run = migration.run_storage_migration_slice
    calls = []

    def busy(home, *args, **kwargs):
        if home == owner and not calls:
            calls.append(home)
            return {"status": "deferred"}
        return original(home, *args, **kwargs)

    def incomplete(home, **kwargs):
        receipt = run(home, **kwargs)
        if home == owner and receipt.get("domain") == "runtime":
            return {**receipt, "reason": "retirement_deferred"}
        return receipt

    monkeypatch.setattr(operation_index_maintenance, "advance_owner_operation_created_index", busy)
    with monkeypatch.context() as patch:
        patch.setattr(migration, "run_storage_migration_slice", incomplete)
        lanes.run()
    lanes.run()
    assert lanes.visits == {owner: 1} and lanes.domains == {owner: len(migration.DOMAIN_ORDER)}
    lanes.run()
    assert not lanes.visits and not lanes.domains


def test_daily_audit_capped_and_never_extended_by_stamp_hits(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch, owners=11)
    lanes.warm()
    lanes.run(seconds=86400 - 5 * 60)
    assert not lanes.visits and not lanes.domains
    visited, migrated = Counter(), Counter()
    # 刚看过、当时没变的人，归档车道要等满一小时才再看；看齐所有人因此多一轮。
    for seconds in (301, 61, 61, 61, 61, 61, _NEXT_LOOK_SECONDS, 61, 61):
        lanes.run(seconds=seconds)
        assert len(lanes.visits) <= 5 and len(lanes.domains) <= 5
        visited.update(lanes.visits)
        migrated.update(lanes.domains)
    assert visited == dict.fromkeys(lanes.homes, 1)
    assert migrated == dict.fromkeys(lanes.homes, len(migration.DOMAIN_ORDER))


def test_far_owner_hint_wakes_both_lanes_and_keeps_view_hint(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch, owners=11)
    lanes.warm()
    owner, key = lanes.homes[-1], lanes.ids[-1]
    lanes.registry.record(key)
    lanes.run()
    assert not lanes.visits and not lanes.domains
    (owner / "runtime.db-wal").touch()
    lanes.registry.note_completed_turn(key)
    lanes.run(_NEXT_LOOK_SECONDS)
    assert lanes.visits == {owner: 1} and lanes.domains == {owner: len(migration.DOMAIN_ORDER)}
    assert lanes.registry.take_view_activity() == key
    assert lanes.registry.take_upgrade_activity() is None
    assert lanes.registry.take_migration_activity() is None


def test_compact_nested_legacy_and_policy_change_reopen_without_early_unlink(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy

    lanes = _Lanes(tmp_path, monkeypatch)
    owner = lanes.homes[-1]
    compact = owner / "compact"
    folder = compact / "evidence" / "thread-one"
    folder.mkdir(parents=True)
    policy = owner / "retention.json"
    policy.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    lanes.warm()
    data = b'{"synthetic":42}'
    path = folder / (hashlib.sha256(data).hexdigest() + ".json")
    path.write_bytes(data)
    lanes.run(_NEXT_LOOK_SECONDS)
    assert set(lanes.domains) == {owner}
    assert path.read_bytes() == data
    assert store_io.read_packed(compact, path.relative_to(compact).parts, max_bytes=1024) == data
    lanes.run()
    lanes.run()
    assert not lanes.domains
    policy.write_text(json.dumps({**MemoryRetentionPolicy().to_dict(), "legal_hold": True}))
    lanes.agent.config.legacy_segment_unlink_grace_days = 0
    lanes.run(_NEXT_LOOK_SECONDS)
    assert owner in lanes.domains and path.is_file()
    policy.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    lanes.run(_NEXT_LOOK_SECONDS)
    assert not path.exists()


def test_cannot_publish_a_torn_observation_or_extend_an_old_one(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(storage_lane_proof, "time", clock)
    tickets = storage_lane_proof.StorageLaneProofs("upgrade")
    source = tmp_path / "runtime.db"
    stamp = tickets.begin(tmp_path, ("v1",),)
    stamp.watch(source)
    source.touch()
    assert not tickets.finish(stamp, ("v1",))
    stamp = tickets.begin(tmp_path, ("v1",))
    stamp.watch(source)
    assert not tickets.finish(stamp, ("v2",))
    stamp = tickets.begin(tmp_path, ("v2",))
    stamp.watch(source)
    assert tickets.finish(stamp, ("v2",))
    recorded = tmp_path.joinpath(*tickets.parts).read_bytes()
    for _ in range(3):
        clock.offset += 6 * 3600
        assert tickets.begin(tmp_path, ("v2",)) is None
    assert tmp_path.joinpath(*tickets.parts).read_bytes() == recorded
    clock.offset += 6 * 3600
    assert tickets.begin(tmp_path, ("v2",)) is not None


def test_legacy_sweep_never_certifies_a_partial_prefix_and_is_bounded(tmp_path, monkeypatch):
    from agent_py_agent.agent.local_storage.cold_segment_engine import IdleStorageScan

    index = tmp_path / "index.sqlite3"
    directory = tmp_path / "evidence"
    directory.mkdir()
    scan = IdleStorageScan(index)
    scan.watch(directory)
    tickets = storage_lane_proof.StorageLaneProofs("migration")
    sweep = storage_lane_proof.LegacySweep(tmp_path)
    sweep.page(scan, "old-cursor", None)
    attempt = tickets.begin(tmp_path, ("v",))
    sweep.seal(attempt)
    assert not tickets.finish(attempt, ("v",))
    sweep.page(scan, None, "cursor-a")
    sweep.page(scan, "other-cursor", None)
    assert not sweep.valid
    sweep.page(scan, None, "cursor-b")
    sweep.page(scan, "cursor-b", None, due=time.time() + 120)
    attempt = tickets.begin(tmp_path, ("v",))
    sweep.seal(attempt)
    assert tickets.finish(attempt, ("v",))
    assert tickets.begin(tmp_path, ("v",)) is None
    (directory / "new.json").touch()
    assert tickets.begin(tmp_path, ("v",)) is not None
    monkeypatch.setattr(storage_lane_proof, "_STORAGE_PROOF_MAX_SOURCES", 1)
    attempt = tickets.begin(tmp_path, ("v",))
    attempt.database(index)
    assert not tickets.finish(attempt, ("v",))


def test_pending_archive_backfill_cannot_be_hidden_by_complete_receipts(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch)
    owner = lanes.homes[0]
    current = migration._load_checkpoint

    def unfinished(home):
        checkpoint, identity = current(home)
        if home != owner:
            return checkpoint, identity
        return {**checkpoint, "unlink": [{"path": "still-pending"}]}, identity

    with monkeypatch.context() as patch:
        # 只在域已返回 complete 后模拟另一个写者留下的未结算意图。
        settled = migration.archive_settled

        def pending(home, proof):
            with patch.context() as nested:
                nested.setattr(migration, "_load_checkpoint", unfinished)
                return settled(home, proof)

        patch.setattr(migration, "archive_settled", pending)
        lanes.run()
        assert owner in lanes.controller._retry
        assert not (owner / "data/storage-migration/migration-idle.json").exists()
    lanes.run()
    assert lanes.domains == {owner: len(migration.DOMAIN_ORDER)}
    lanes.run()
    assert not lanes.domains


def test_inner_scan_generation_does_not_depend_on_outer_ticket(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch)
    calls = Counter()
    actual = shadow_rebuild.automatic_shadow_rebuild_step

    def observe(db, **kwargs):
        calls[db] += 1
        return actual(db, **kwargs)

    monkeypatch.setattr(shadow_rebuild, "automatic_shadow_rebuild_step", observe)
    lanes.warm()
    assert calls == dict.fromkeys(lanes.stores, 1)

    def direct():
        for owner in lanes.homes:
            lanes.worker._store_progress.clear()
            for _ in range(10):
                if lanes.worker._advance_owner(owner, lambda: True):
                    break
            else:
                pytest.fail("同一库的有界复核未结束")
        lanes.worker._store_progress.clear()

    direct()
    assert calls == dict.fromkeys(lanes.stores, 1)
    monkeypatch.setattr(schema, "RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION", schema.RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION + 1)
    direct()
    assert calls == dict.fromkeys(lanes.stores, 2)
    lanes.run()
    assert set(lanes.visits) == set(lanes.homes)
    assert calls == dict.fromkeys(lanes.stores, 2)


def _backup(store, index, age_days):
    backup = store.with_name(f"{store.name}.bak-{index}-" + "b" * 32)
    backup.write_bytes(store.read_bytes())
    backup.chmod(0o600)
    mtime = time.time() - age_days * 86400
    os.utime(backup, (mtime, mtime))
    return backup


def test_backup_mutations_resume_pages_before_one_final_verification(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch)
    store = lanes.stores[0]
    old = shadow_rebuild.SHADOW_REBUILD_BACKUP_RETENTION_DAYS + 1
    expired = [_backup(store, n, old) for n in range(1, 9)]
    young = [_backup(store, n, 0) for n in range(9, 14)]
    original = shadow_rebuild.prune_expired_shadow_backups
    positions = []

    def small_pages(db, **kwargs):
        if db == store:
            positions.append(bool(kwargs["cursor"]))
            kwargs["budget"] = upgrade.StorageLaneBudget(2, None, lanes.clock.monotonic() + 5)
        return original(db, **kwargs)

    monkeypatch.setattr(shadow_rebuild, "prune_expired_shadow_backups", small_pages)
    lanes.run()
    assert len(positions) > 5 and positions.count(False) <= 2
    assert not any(p.exists() for p in expired)
    assert all(p.is_file() for p in young)
    lanes.run()
    assert not lanes.visits


def test_existing_backup_mtime_reopens_only_its_owner(tmp_path, monkeypatch):
    lanes = _Lanes(tmp_path, monkeypatch)
    backup = _backup(lanes.stores[1], 1, 0)
    lanes.warm()
    old = time.time() - (shadow_rebuild.SHADOW_REBUILD_BACKUP_RETENTION_DAYS + 1) * 86400
    os.utime(backup, (old, old))
    lanes.run(_NEXT_LOOK_SECONDS)
    assert lanes.visits == {lanes.homes[1]: 1}
    assert not backup.exists()


@pytest.mark.parametrize("changed", [False, True], ids=["stable", "source-replaced"])
def test_one_entry_legacy_continuation_reuses_only_unchanged_archive(tmp_path, monkeypatch, changed):
    lanes = _Lanes(tmp_path, monkeypatch)
    owner = lanes.homes[1]
    data = json.dumps({"output": "paged"}).encode()
    digest = hashlib.sha256(data).hexdigest()
    path = owner.joinpath(*tool_result_blobs.legacy_parts(digest))
    path.parent.mkdir(parents=True)
    lanes.warm()
    original = tool_result_blobs.compact_legacy_tool_result_blobs_slice
    pages = []

    def one(home, **options):
        if home != owner:
            return original(home, **options)
        result = original(home, **{**options, "max_entries": 1})
        pages.append((result["packed"], result["complete"]))
        if changed and result["packed"]:
            # 跨片推进前改变另一条收据覆盖的来源。旧归档前缀不能掩盖新输入。
            (owner / "runtime.db-wal").touch()
        return result

    monkeypatch.setattr(tool_result_blobs, "compact_legacy_tool_result_blobs_slice", one)
    path.write_bytes(data)
    lanes.run(_NEXT_LOOK_SECONDS)
    assert pages == [(1, False), (0, True)]
    assert lanes.domains == {owner: len(migration.DOMAIN_ORDER) * (2 if changed else 1)}
    assert path.is_file()
    lanes.run()
    assert not lanes.domains and len(pages) == 2


@pytest.mark.parametrize("arrival", [False, True], ids=["stable", "earlier-shard-arrival"])
def test_expired_slice_resumes_without_rewalking_unchanged_shards(tmp_path, monkeypatch, arrival):
    lanes = _Lanes(tmp_path, monkeypatch)
    owner = lanes.homes[1]
    payload = b'{"output": "synthetic"}'
    other = b'{"output": "paged"}'
    late = owner.joinpath(*tool_result_blobs.legacy_parts(hashlib.sha256(payload).hexdigest()))
    early = owner.joinpath(*tool_result_blobs.legacy_parts(hashlib.sha256(other).hexdigest()))
    late.parent.mkdir(parents=True)
    early.parent.mkdir()
    lanes.warm()
    late.write_bytes(payload)
    marker = late.parent.parent / ".locks"
    assert not marker.exists()
    visits = []
    original = tool_result_blobs._discover

    def observe(home, db, shard, *args, **kwargs):
        result = original(home, db, shard, *args, **kwargs)
        if home == owner:
            visits.append(shard)
            if len(visits) == 134:
                assert kwargs["deadline"] == lanes.clock.monotonic() + 0.075
                lanes.clock.offset = kwargs["deadline"]
            if arrival and marker.exists() and not early.exists():
                early.write_bytes(other)  # 同一次合包中，已走过的分片又有新到的旧件。
        return result

    monkeypatch.setattr(tool_result_blobs, "_discover", observe)
    page = tool_result_blobs.directory_page

    def unlisted(home, parts, *args, **kwargs):
        # 根目录一页列得完就只走在场的分片，看不到“走到一半到点”；这里只测逐片走，当作没列完。
        return ([], {}, False) if parts == tool_result_blobs.ROOT else page(home, parts, *args, **kwargs)

    monkeypatch.setattr(tool_result_blobs, "directory_page", unlisted)
    lanes.run(_NEXT_LOOK_SECONDS)
    assert visits == list(range(134))
    assert lanes.domains == {owner: len(migration.DOMAIN_ORDER)}
    assert owner in lanes.controller._retry and not marker.exists()
    lanes.run()
    assert not lanes.domains and visits[134] == 134 and marker.is_dir()
    assert tool_result_blobs.read_packed(owner, hashlib.sha256(payload).hexdigest()) == payload
    pages = len(visits)
    lanes.run(_NEXT_LOOK_SECONDS)
    # 一小时后重看：什么都没变就不再走一遍；迟到的旧件改了归档目录，这个人的各类要再看一次。
    assert lanes.domains == ({owner: len(migration.DOMAIN_ORDER)} if arrival else {})
    if arrival:
        assert visits[pages] == 0
        assert tool_result_blobs.read_packed(owner, hashlib.sha256(other).hexdigest()) == other
    else:
        assert len(visits) == pages
    pages = len(visits)
    lanes.run()
    assert not lanes.domains and len(visits) == pages
