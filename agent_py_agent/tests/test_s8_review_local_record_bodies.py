"""T8-04/T8-08：旧平铺正文迁移提交后清理失败不把已提交的写入报成失败，删除记录时按 ID 先擦后删留下的旧副本；
写入在 files 目录被删后先补建目录再发表分桶清单。"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
from contextlib import closing

import pytest

from agent_py_agent.agent.local_storage import PREVIEW_CHARS
from agent_py_agent.agent.local_storage.store import LocalStore

_RECORD = "existing-record"
_OLD_BODY = "committed old body\n" + "旧" * PREVIEW_CHARS
_NEW_BODY = "committed new body\n" + "新" * PREVIEW_CHARS
_OTHER_BODY = "other body\n" + "别" * PREVIEW_CHARS


def _digest_path(store, body):
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return store.files_dir / digest[:2] / f"{digest}.txt"


# 函数用途: 以固定身份调用真实 upsert。
def _upsert(store, content):
    return store.upsert_record(source_type="test", source_id="event", title="record", content=content,
                               record_id=_RECORD)


# 函数用途: 建一条正文仍在旧版平铺路径上的记录，返回库、平铺路径与新分桶路径。
def _legacy_record(tmp_path):
    store = LocalStore(tmp_path / "index.db", enable_fts=False)
    old_bucketed = store.root / _upsert(store, _OLD_BODY).content_path
    flat = store.files_dir / f"{_RECORD}.txt"
    old_bucketed.rename(flat)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("UPDATE records SET content_path = ? WHERE id = ?", (str(flat.relative_to(store.root)), _RECORD))
    return store, flat, _digest_path(store, _NEW_BODY)


# 函数用途: 让指定路径的 unlink 失败（其余照常），模拟提交后的清理失败或进程中断。
def _failing_unlink(store, monkeypatch, *failing):
    real = store._unlink_body

    # 函数用途: 命中失败路径时抛 PermissionError，否则执行原删除。
    def unlink(path):
        if path in failing:
            raise PermissionError(13, "unlink refused", str(path))
        real(path)

    monkeypatch.setattr(store, "_unlink_body", unlink)


# 函数用途: 记下删除记录时被擦除（写空）的正文路径，照常执行原擦除。
def _wiped(store, monkeypatch):
    wiped = []
    real_locked = store._write_body_locked
    real_unlocked = store._write_body_unlocked
    in_locked = False

    # 函数用途: 记录擦除路径后调用原写入。
    def write_locked(path, content):
        nonlocal in_locked
        if content == "":
            wiped.append(path)
        in_locked = True
        try:
            real_locked(path, content)
        finally:
            in_locked = False

    def write_unlocked(path, content):
        if content == "" and not in_locked:
            wiped.append(path)
        real_unlocked(path, content)

    monkeypatch.setattr(store, "_write_body_locked", write_locked)
    monkeypatch.setattr(store, "_write_body_unlocked", write_unlocked)
    return wiped


# 函数用途: 迁移已提交、旧平铺副本删不掉时 upsert 照常返回新结果；之后删除记录连同旧副本一起擦掉删掉。
def test_failed_flat_cleanup_keeps_the_committed_upsert_and_delete_scrubs_it(tmp_path, monkeypatch):
    store, flat, bucketed = _legacy_record(tmp_path)
    _failing_unlink(store, monkeypatch, flat)
    result = _upsert(store, _NEW_BODY)
    assert store.root / result.content_path == bucketed
    assert result.content == _NEW_BODY
    assert flat.read_text() == _OLD_BODY
    monkeypatch.undo()
    assert store.delete_record(_RECORD) is True
    assert not flat.exists() and not bucketed.exists()
    assert store.get_record(_RECORD) is None


# 函数用途: 删除记录先擦后删：两份正文都删不掉时也都已写空，旧明文不留在磁盘上。
def test_delete_wipes_the_stale_flat_copy_before_unlinking(tmp_path, monkeypatch):
    store, flat, bucketed = _legacy_record(tmp_path)
    _failing_unlink(store, monkeypatch, flat)
    _upsert(store, _NEW_BODY)
    monkeypatch.undo()
    wiped = _wiped(store, monkeypatch)
    _failing_unlink(store, monkeypatch, flat, bucketed)
    assert store.delete_record(_RECORD) is True
    assert set(wiped) == {flat, bucketed}
    assert flat.read_text() == "" and bucketed.read_text() == ""


# 函数用途: 没有旧副本、或正文本身就在平铺路径上时，删除只擦当前正文一次，不凭空新建平铺文件。
@pytest.mark.parametrize("layout", ["bucketed", "flat"])
def test_delete_without_a_stale_copy_wipes_only_the_content_path(tmp_path, monkeypatch, layout):
    store, flat, bucketed = _legacy_record(tmp_path)
    if layout == "bucketed":
        _upsert(store, _NEW_BODY)
        assert not flat.exists()
    wiped = _wiped(store, monkeypatch)
    assert store.delete_record(_RECORD) is True
    assert wiped == [bucketed if layout == "bucketed" else flat]
    assert not flat.exists() and not bucketed.exists()


# 函数用途: files 目录在初始化后被删时，写入先按 0700 补建目录再发表清单与正文。
def test_upsert_recreates_a_missing_files_directory(tmp_path):
    store = LocalStore(tmp_path / "index.db", enable_fts=False)
    shutil.rmtree(store.files_dir)
    result = _upsert(store, _NEW_BODY)
    assert (store.root / result.content_path).read_text() == _NEW_BODY
    if os.name != "nt":
        assert stat.S_IMODE(store.files_dir.lstat().st_mode) == 0o700


# 函数用途: 多段记录 ID（旧库或外部写入的行）不推平铺路径；它"推出"的路径正好是别的记录的分桶正文时也不碰。
def test_multi_component_record_id_never_derives_a_flat_path(tmp_path):
    store = LocalStore(tmp_path / "index.db", enable_fts=False)
    other = store.root / _upsert(store, _OTHER_BODY).content_path
    odd = f"{other.parent.name}/{other.stem}"
    assert store.files_dir / f"{odd}.txt" == other
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO records (id, source_type, source_id, title, content_path, content_hash, content_preview,"
            " metadata_json, visibility, created_at, updated_at) SELECT ?, source_type, source_id, title, ?,"
            " content_hash, content_preview, metadata_json, visibility, created_at, updated_at FROM records WHERE id = ?",
            (odd, "files/elsewhere.txt", _RECORD))
    assert store.delete_record(odd) is True
    assert other.read_text() == _OTHER_BODY
