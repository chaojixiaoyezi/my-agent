# 模块用途: 验证真实磁盘分桶、旧布局兼容和 SQLite 提交前后故障边界。
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import sharded_dir_routing as routing
from agent_py_agent.agent.common.global_write_commit import global_write_commit_scope
from agent_py_agent.agent.conversation import display_archive as archive
from agent_py_agent.agent.conversation import display_archive_maintenance as maintenance
from agent_py_agent.agent.gateway_parts.business_api_v13_readers import _OwnerReaders
from agent_py_agent.agent.local_storage.records import confirm_local_store_files_legacy_empty
from agent_py_agent.agent.local_storage.store import LocalStore


# 函数用途: 创建正常展示归档，返回会话存储与规范根。
@pytest.fixture
def display_store(tmp_path):
    thread = SimpleNamespace(thread_id="thread", owner_id="owner")
    threads = SimpleNamespace(load=lambda _: thread, require=lambda _: thread)
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path), threads=threads)
    return store, tmp_path / "display_archives"


# 函数用途: 通过真实发布入口生成归档及其预期磁盘路径。
def _publish(store, root, text):
    reference = archive.archive_display_rows(
        SimpleNamespace(conversation_store=store), thread_id="thread", rows=[{"text": text}],
    )
    archive_id = reference["archive_id"]
    return reference, root / archive_id[:2] / archive_id


# LLM: 原子换版保持同样的 mtime 和文件大小，只有 inode 变化仍须使缓存失效。
# 函数用途: 核对清单合同、缓存命中和换版失效。
def test_manifest_cache_tracks_file_identity(tmp_path, monkeypatch):
    manifest = tmp_path / routing.ROUTING_MANIFEST_NAME
    state = routing.ensure_routing_manifest(tmp_path, strategy="hash_prefix_2")
    assert state == {
        "schema": "sharded_dir_routing.v1", "version": 2, "strategy": "hash_prefix_2",
        "legacy_flat_empty": False, "marked_empty_at": None,
    }
    raw = manifest.read_bytes()
    original = routing._decode_routing_state
    parses = []

    # 函数用途: 记录实际解析次数，结果仍走生产解码。
    def observe(payload):
        parses.append(payload)
        return original(payload)

    monkeypatch.setattr(routing, "_decode_routing_state", observe)
    snapshot = routing.read_routing_state(tmp_path)
    snapshot["legacy_flat_empty"] = True
    (tmp_path / "unrelated").touch()
    assert routing.legacy_fallback_enabled(tmp_path)
    assert len(parses) == 1
    metadata = manifest.stat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(raw.replace(b"false", b"true "))
    os.utime(replacement, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    replacement.replace(manifest)
    assert not routing.legacy_fallback_enabled(tmp_path)
    assert len(parses) == 2
    assert routing.ensure_routing_manifest(tmp_path, strategy="hash_prefix_2")["legacy_flat_empty"] is True


# 函数用途: 验证不可用或旧版的清单都保留平铺读取。
@pytest.mark.parametrize("payload", [None, "{", "[]", '{"schema":"sharded_dir_routing.v1","version":1,"legacy_flat_empty":true}'])
def test_unusable_manifest_retains_legacy_routing(tmp_path, payload):
    if payload is not None:
        (tmp_path / routing.ROUTING_MANIFEST_NAME).write_text(payload)
    assert routing.legacy_fallback_enabled(tmp_path)


# 函数用途: 超限清单只保留旧布局读取，不阻止读者定位归档。
def test_oversized_manifest_retains_legacy_routing(tmp_path):
    (tmp_path / routing.ROUTING_MANIFEST_NAME).write_bytes(b" " * 10_000)
    assert routing.legacy_fallback_enabled(tmp_path)


# LLM: 使用真实业务日志入口核验新旧布局；归档 ID 的扇出不改变对外引用。
# 函数用途: 同时验证展示分页与业务日志的两种磁盘布局。
def test_display_and_business_log_read_both_layouts(display_store):
    store, root = display_store
    sharded, new_dir = _publish(store, root, "new body")
    legacy, legacy_dir = _publish(store, root, "old body")
    flat = root / legacy["archive_id"]
    legacy_dir.rename(flat)
    assert new_dir.is_dir()
    assert not (root / sharded["archive_id"]).exists()
    reader = _OwnerReaders(root.parent, "owner", store, None)
    for reference, directory, body in ((sharded, new_dir, "new body"), (legacy, flat, "old body")):
        archive_id = reference["archive_id"]
        assert archive.resolve_display_archive_dir(root, archive_id) == directory
        assert archive.read_display_archive_page(store, reference, 0)["rows"][0]["text"] == body
        assert reader.logs({"source_ref": archive_id}).records[0].value["chunks"][0]["text"] == body


# LLM: 清单标记仅在根无平铺归档时发表，之后缺失路径不能触发任何平铺目录探测。
# 函数用途: 检查退役标记和跳过旧路径的实际文件系统调用。
def test_mark_requires_no_flat_archive_and_skips_legacy_stat(display_store, monkeypatch):
    store, root = display_store
    reference, sharded = _publish(store, root, "body")
    archive_id = reference["archive_id"]
    flat = root / archive_id
    sharded.rename(flat)

    # 函数用途: 按旧展示布局的精确编号判定平铺条目。
    def is_flat(entry):
        return entry.name == archive_id

    assert not routing.confirm_and_mark_legacy_flat_empty(root, strategy="hash_prefix_2", is_legacy_entry=is_flat)
    assert routing.legacy_fallback_enabled(root)
    flat.rename(sharded)
    assert routing.confirm_and_mark_legacy_flat_empty(root, strategy="hash_prefix_2", is_legacy_entry=is_flat)
    assert routing.read_routing_state(root)["marked_empty_at"] > 0
    sharded.rename(root.parent / "removed")
    original = os.stat

    # 函数用途: 拒绝标记后对旧归档名的路径或相对 FD 探测。
    def guarded_stat(path, *args, **kwargs):
        if not isinstance(path, int):
            assert os.fspath(path) != str(flat)
        if path == archive_id:
            assert os.fstat(kwargs["dir_fd"]).st_ino != root.lstat().st_ino
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", guarded_stat)
    with pytest.raises(archive.DisplayArchiveError) as failure:
        archive.read_display_archive_page(store, reference, 0)
    assert failure.value.code == "DISPLAY_ARCHIVE_UNAVAILABLE"


# 函数用途: 确保不跟随软链接桶、也不经同编号旧目录绕开危险桶。
def test_bucket_symlink_is_not_read_or_compacted(display_store):
    store, root = display_store
    reference, directory = _publish(store, root, "do not follow")
    bucket = directory.parent
    moved = root.parent / "outside"
    bucket.rename(moved)
    bucket.symlink_to(moved, target_is_directory=True)
    (root / reference["archive_id"]).mkdir()
    with pytest.raises(archive.DisplayArchiveError) as failure:
        archive.resolve_display_archive_dir(root, reference["archive_id"])
    assert failure.value.code == "DISPLAY_ARCHIVE_UNAVAILABLE"
    assert maintenance.compact_display_archives(store, min_age_days=0)["errors"] >= 1
    assert not (moved / directory.name / "pages_bundle.json").exists()


# LLM: 混合布局经真实合页、墓碑、移除三阶段，无平铺项后才关闭兼容。
# 函数用途: 验证维护处理实际桶父目录，并标记已清空的旧布局。
def test_maintenance_compacts_and_expires_both_layouts(display_store):
    store, root = display_store
    newer, new_dir = _publish(store, root, "bucketed")
    older, old_dir = _publish(store, root, "legacy")
    flat = root / older["archive_id"]
    old_dir.rename(flat)
    now = 2_000_000_000.0
    day = 86400
    for directory in (new_dir, flat):
        os.utime(directory / "manifest.json", (now - 2 * day,) * 2)
    assert maintenance.compact_display_archives(store, now=now)["compacted"] == 2
    assert routing.legacy_fallback_enabled(root)
    assert archive.read_display_archive_page(store, newer, 0)["rows"][0]["text"] == "bucketed"
    assert archive.read_display_archive_page(store, older, 0)["rows"][0]["text"] == "legacy"
    assert maintenance.prune_expired_display_archives(store, now=now + 20 * day)["expired"] == 2
    for reference in (newer, older):
        with pytest.raises(archive.DisplayArchiveError) as failure:
            archive.read_display_archive_page(store, reference, 0)
        assert failure.value.code == "DISPLAY_ARCHIVE_EXPIRED"
    assert maintenance.prune_expired_display_archives(store, now=now + 55 * day)["removed"] == 2
    assert not new_dir.exists() and not flat.exists()
    assert not routing.legacy_fallback_enabled(root)
    assert not maintenance._display_archive_lane_nonempty(root.parent)


# 函数用途: 全部有效桶为空时归档维护通道不再反复提交空批次。
def test_lane_preflight_recognizes_all_buckets_empty(display_store):
    _, root = display_store
    root.mkdir()
    for bucket in range(256):
        (root / f"{bucket:02x}").mkdir()
    assert maintenance.compact_display_archives(root)["errors"] == 0
    assert not routing.legacy_fallback_enabled(root)
    assert not maintenance._display_archive_lane_nonempty(root.parent)


# LLM: 桶中占位条目和根一样消耗预算；观测到的迭代量包含首次扫描和断点续扫。
# 函数用途: 验证桶扫描跨片继续，不在最后一片重新遍历根。
def test_nested_maintenance_scan_keeps_entry_budget(display_store, monkeypatch):
    store, root = display_store
    root.mkdir()
    bucket = root / "aa"
    bucket.mkdir()
    for index in range(300):
        (bucket / f"unrelated-{index:03}").touch()
    expected = (bucket.stat().st_dev, bucket.stat().st_ino)
    walked = []
    original = maintenance._archive_scan_entries

    # 函数用途: 统计根与真实桶的所有逻辑条目，不替代生产迭代。
    def observed(*args):
        for name, parent, invalid in original(*args):
            walked[-1].append(name)
            yield name, parent, invalid

    monkeypatch.setattr(maintenance, "_archive_scan_entries", observed)
    for _ in range(8):
        walked.append([])
        result = maintenance.compact_display_archives(store, max_archives=1)
        assert not result["errors"]
        assert len(walked[-1]) <= 64
        if not routing.legacy_fallback_enabled(root):
            break
    assert not routing.legacy_fallback_enabled(root)
    assert len({name for window in walked for name in window if name.startswith("unrelated-")}) == 300
    assert (bucket.stat().st_dev, bucket.stat().st_ino) == expected


# 函数用途: 用实际数据库和正文建立旧版记录，供更新与故障用例复用。
def _legacy_record(tmp_path):
    store = LocalStore(tmp_path / "index.db", enable_fts=False)
    record_id = "existing-record"
    entry = _upsert(store, record_id, "committed old body")
    prefix = hashlib.sha256(record_id.encode()).hexdigest()[:2]
    bucketed = store.files_dir / prefix / f"{record_id}.txt"
    flat = store.files_dir / f"{record_id}.txt"
    assert store.root / entry.content_path == bucketed and bucketed.is_file()
    bucketed.rename(flat)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("UPDATE records SET content_path = ? WHERE id = ?", (str(flat.relative_to(store.root)), record_id))
    return store, record_id, flat, bucketed


# 函数用途: 以同一逻辑身份调用真实 upsert。
def _upsert(store, record_id, content):
    return store.upsert_record(
        source_type="test", source_id="event", title="record", content=content, record_id=record_id,
    )


# 函数用途: 校验普通模式和协调器模式均在提交后迁移旧版正文。
@pytest.mark.parametrize("coordinator", [False, True])
def test_local_store_migrates_committed_flat_path(tmp_path, coordinator):
    store, record_id, flat, bucketed = _legacy_record(tmp_path)
    assert store.get_record(record_id).content == "committed old body"
    assert not confirm_local_store_files_legacy_empty(store.files_dir)
    with global_write_commit_scope(lambda leaf: leaf()):
        if coordinator:
            (store.files_dir / routing.ROUTING_MANIFEST_NAME).unlink()
            store = LocalStore(store.db_path, enable_fts=False, coordinator_io=True)
        result = _upsert(store, record_id, "committed new body")
    assert store.root / result.content_path == bucketed
    assert bucketed.read_text() == "committed new body"
    assert not flat.exists()
    assert confirm_local_store_files_legacy_empty(store.files_dir)


# LLM: 触发器让真实数据库在修改路径时拒绝提交，已写到桶中的孤儿正文不能取代权威行。
# 函数用途: 验证 SQL 提交之前故障保留旧路径和旧正文。
def test_local_store_failure_before_commit_keeps_flat_authority(tmp_path):
    store, record_id, flat, bucketed = _legacy_record(tmp_path)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON records
                     BEGIN SELECT RAISE(ABORT, 'interrupted before commit'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted before commit"):
        _upsert(store, record_id, "uncommitted body")
    assert bucketed.read_text() == "uncommitted body"
    result = store.get_record(record_id)
    assert store.root / result.content_path == flat
    assert result.content == "committed old body"
    flat.unlink()
    assert store.get_record(record_id).content != "uncommitted body"


# LLM: 在正文已发表但桶目录项不能确认持久时，SQL 仍须保留旧路径。
# 函数用途: 注入桶目录刷盘故障，验证提交与旧正文清理均未发生。
def test_local_store_failed_bucket_sync_keeps_flat_authority(tmp_path, monkeypatch):
    store, record_id, flat, bucketed = _legacy_record(tmp_path)

    # 函数用途: 在迁移正文落盘后拒绝继续提交。
    def interrupted():
        assert bucketed.read_text() == "uncommitted body"
        raise OSError("bucket directory sync failed")

    monkeypatch.setattr(store, "_sync_migrated_bucket", interrupted)
    with pytest.raises(OSError, match="bucket directory sync failed"):
        _upsert(store, record_id, "uncommitted body")
    result = store.get_record(record_id)
    assert store.root / result.content_path == flat
    assert result.content == "committed old body"


# LLM: 删除失败模拟进程在提交以后中断，旧副本仅是孤儿，读者按 SQLite 指向读取；记录已提交，upsert 照常返回（T8-04）。
# 函数用途: 验证提交后清理失败不恢复旧路径，也不把已提交的写入报成失败。
def test_local_store_failure_after_commit_leaves_only_orphan(tmp_path, monkeypatch):
    store, record_id, flat, bucketed = _legacy_record(tmp_path)

    # 函数用途: 在清理入口读取已提交行，然后模拟旧副本暂时无法移除。
    def interrupted(path):
        assert path == flat
        assert store.root / store.get_record(record_id).content_path == bucketed
        raise OSError("interrupted after commit")

    monkeypatch.setattr(store, "_unlink_body", interrupted)
    assert store.root / _upsert(store, record_id, "committed new body").content_path == bucketed
    assert flat.read_text() == "committed old body"
    assert store.get_record(record_id).content == "committed new body"
    bucketed.unlink()
    assert store.get_record(record_id).content != "committed old body"
