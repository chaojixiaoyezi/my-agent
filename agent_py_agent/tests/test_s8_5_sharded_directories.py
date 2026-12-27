# 模块用途: 验证真实磁盘分桶、旧布局兼容和 SQLite 提交前后故障边界。
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import sharded_dir_routing as routing
from agent_py_agent.agent.conversation import display_archive as archive
from agent_py_agent.agent.local_storage.records import confirm_local_store_files_legacy_empty
from agent_py_agent.agent.local_storage.store import LocalStore


# 函数用途: 创建正常展示归档，返回会话存储与规范根。
@pytest.fixture
def display_store(tmp_path):
    thread = SimpleNamespace(thread_id="thread", owner_id="owner")
    threads = SimpleNamespace(load=lambda _: thread, require=lambda _: thread)
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path), threads=threads)
    return store, tmp_path / "display_archives"


def legacy_archive(root, text="旧原文", form="page", *, flat=False):
    key = uuid.uuid4().hex
    folder = root / key if flat else archive.display_archive_dir(root, key)
    folder.mkdir(parents=True)
    ref = dict(schema=archive.DISPLAY_ARCHIVE_SCHEMA, archive_id=key, thread_id="thread",
               page_count=1, row_count=1, char_count=len(text))
    rows = [dict(text=text, kind="text", row_index=0, part_index=0, part_count=1)]
    if form == "page":
        (folder / "0.json").write_text(json.dumps({"rows": rows}))
    elif form == "bundle":
        bundle = dict(schema=archive.DISPLAY_BUNDLE_SCHEMA, archive_id=key, thread_id="thread", pages=[rows])
        (folder / "pages_bundle.json").write_text(json.dumps(bundle))
    (folder / "manifest.json").write_text(json.dumps(dict(ref, expired=True, expired_at=1) if form == "stub" else ref))
    return ref, folder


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




def test_stale_routing_mark_does_not_hide_restored_flat_archive(display_store):
    store, root = display_store
    reference, sharded = legacy_archive(root)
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
    sharded.rename(flat)
    assert archive.read_display_archive_page(store, reference, 0)["rows"][0]["text"] == "旧原文"
    assert not routing.legacy_fallback_enabled(root)


def test_bucket_symlink_is_not_read(display_store):
    store, root = display_store
    reference, directory = legacy_archive(root)
    bucket = directory.parent
    moved = root.parent / "outside"
    bucket.rename(moved)
    bucket.symlink_to(moved, target_is_directory=True)
    (root / reference["archive_id"]).mkdir()
    with pytest.raises(archive.DisplayArchiveError) as failure:
        archive.resolve_display_archive_dir(root, reference["archive_id"])
    assert failure.value.code == "DISPLAY_ARCHIVE_UNAVAILABLE"


from agent_py_agent.agent.local_storage import PREVIEW_CHARS

_OLD_BODY = "committed old body\n" + "旧" * PREVIEW_CHARS
_NEW_BODY = "committed new body\n" + "新" * PREVIEW_CHARS
_UNCOMMITTED_BODY = "uncommitted body\n" + "未" * PREVIEW_CHARS


def _digest_path(store, body):
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return store.files_dir / digest[:2] / f"{digest}.txt"


# 函数用途: 用实际数据库和正文建立旧版记录，供更新与故障用例复用。
def _legacy_record(tmp_path):
    store = LocalStore(tmp_path / "index.db", enable_fts=False)
    record_id = "existing-record"
    entry = _upsert(store, record_id, _OLD_BODY)
    old_bucketed = _digest_path(store, _OLD_BODY)
    flat = store.files_dir / f"{record_id}.txt"
    assert store.root / entry.content_path == old_bucketed and old_bucketed.is_file()
    old_bucketed.rename(flat)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("UPDATE records SET content_path = ? WHERE id = ?", (str(flat.relative_to(store.root)), record_id))
    return store, record_id, flat


# 函数用途: 以同一逻辑身份调用真实 upsert。
def _upsert(store, record_id, content):
    return store.upsert_record(
        source_type="test", source_id="event", title="record", content=content, record_id=record_id,
    )


# 检查已启动和从缺失清单重开的存储都按事务提交后迁移。
@pytest.mark.parametrize("reopen_without_manifest", [False, True])
def test_local_store_migrates_committed_flat_path(tmp_path, reopen_without_manifest):
    store, record_id, flat = _legacy_record(tmp_path)
    bucketed = _digest_path(store, _NEW_BODY)
    assert store.get_record(record_id).content == _OLD_BODY
    assert not confirm_local_store_files_legacy_empty(store.files_dir)
    if reopen_without_manifest:
        (store.files_dir / routing.ROUTING_MANIFEST_NAME).unlink(missing_ok=True)
        store = LocalStore(store.db_path, enable_fts=False)
    result = _upsert(store, record_id, _NEW_BODY)
    assert store.root / result.content_path == bucketed
    assert bucketed.read_text() == _NEW_BODY
    assert not flat.exists()
    assert confirm_local_store_files_legacy_empty(store.files_dir)


# LLM: 触发器让真实数据库在修改路径时拒绝提交，已写到桶中的孤儿正文不能取代权威行。
# 函数用途: 验证 SQL 提交之前故障保留旧路径和旧正文。
def test_local_store_failure_before_commit_keeps_flat_authority(tmp_path):
    store, record_id, flat = _legacy_record(tmp_path)
    bucketed = _digest_path(store, _UNCOMMITTED_BODY)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON records
                     BEGIN SELECT RAISE(ABORT, 'interrupted before commit'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted before commit"):
        _upsert(store, record_id, _UNCOMMITTED_BODY)
    assert bucketed.read_text() == _UNCOMMITTED_BODY
    result = store.get_record(record_id)
    assert store.root / result.content_path == flat
    assert result.content == _OLD_BODY
    flat.unlink()
    assert store.get_record(record_id).content != _UNCOMMITTED_BODY


# LLM: 在正文已发表但桶目录项不能确认持久时，SQL 仍须保留旧路径。
# 函数用途: 注入桶目录刷盘故障，验证提交与旧正文清理均未发生。
def test_local_store_failed_bucket_sync_keeps_flat_authority(tmp_path, monkeypatch):
    store, record_id, flat = _legacy_record(tmp_path)
    bucketed = _digest_path(store, _UNCOMMITTED_BODY)

    # 函数用途: 在迁移正文落盘后拒绝继续提交。
    def interrupted():
        assert bucketed.read_text() == _UNCOMMITTED_BODY
        raise OSError("bucket directory sync failed")

    monkeypatch.setattr(store, "_sync_migrated_bucket", interrupted)
    with pytest.raises(OSError, match="bucket directory sync failed"):
        _upsert(store, record_id, _UNCOMMITTED_BODY)
    result = store.get_record(record_id)
    assert store.root / result.content_path == flat
    assert result.content == _OLD_BODY


# LLM: 删除失败模拟进程在提交以后中断，旧副本仅是孤儿，读者按 SQLite 指向读取；记录已提交，upsert 照常返回（T8-04）。
# 函数用途: 验证提交后清理失败不恢复旧路径，也不把已提交的写入报成失败。
def test_local_store_failure_after_commit_leaves_only_orphan(tmp_path, monkeypatch):
    store, record_id, flat = _legacy_record(tmp_path)
    bucketed = _digest_path(store, _NEW_BODY)

    # 函数用途: 在清理入口读取已提交行，然后模拟旧副本暂时无法移除。
    def interrupted(path):
        assert path == flat
        assert store.root / store.get_record(record_id).content_path == bucketed
        raise OSError("interrupted after commit")

    monkeypatch.setattr(store, "_unlink_body", interrupted)
    assert store.root / _upsert(store, record_id, _NEW_BODY).content_path == bucketed
    assert flat.read_text() == _OLD_BODY
    assert store.get_record(record_id).content == _NEW_BODY
    bucketed.unlink()
    assert store.get_record(record_id).content != _OLD_BODY
