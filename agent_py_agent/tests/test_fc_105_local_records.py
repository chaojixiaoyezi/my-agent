"""Task 105: 短正文只写 local.db 同事务、长正文按摘要无锁写一次、先库后老 txt 读取与 1208 导回契约。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.bounded_walk import directory_page
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.local_storage import (
    PREVIEW_CHARS,
    LocalRecordInput,
    LocalStore,
    maintenance,
    schema,
    shadow_rebuild,
    short_body_export,
)
from agent_py_agent.agent.local_storage import short_body_inventory as inventory
from agent_py_agent.agent.local_storage.records import DERIVED_RECORD_TTL_SECONDS, SHORT_BODY_CURSOR
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget
from agent_py_agent.tests.support.slice_clock import module_clock

OWNERS = ("local/main", "providers/feishu/users/ou_105_check")
RELEASE_1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
# measured: Task 105 单问本地记录与维护路径文件系统调用硬上限（基线 496 次 -> <= 75 次）
MAX_TURN_LOCAL_STORE_FS_CALLS_COUNT = 75

_ACTIVE_FS_TRACE: ContextVar[tuple[str, list[tuple[str, str]]] | None] = ContextVar(
    "_ACTIVE_FS_TRACE", default=None,
)


def _audit_listener(event: str, args: tuple) -> None:
    active = _ACTIVE_FS_TRACE.get()
    if active is None:
        return
    prefix, events = active
    if event == "open":
        target = args[0] if args else None
        if isinstance(target, (str, os.PathLike)):
            text = os.fspath(target)
            if text.startswith(prefix) or not os.path.isabs(text):
                events.append((event, text))
        elif isinstance(target, int):
            events.append((event, f"fd:{target}"))
    elif event in {
        "os.scandir",
        "os.mkdir",
        "os.chmod",
        "os.unlink",
        "os.remove",
        "os.rename",
        "os.replace",
        "sqlite3.connect",
    }:
        target = args[0] if args else ""
        text = os.fspath(target) if isinstance(target, (str, os.PathLike)) else str(target)
        if not text or text.startswith(prefix) or not os.path.isabs(text):
            events.append((event, text))


sys.addaudithook(_audit_listener)


@contextmanager
def _count_owner_fs_calls(monkeypatch: pytest.MonkeyPatch, owner_root: Path):
    prefix = str(owner_root.resolve())
    events: list[tuple[str, str]] = []
    real_stat = os.stat
    real_lstat = os.lstat

    def _record_stat(kind: str, fn, path, *args, **kwargs):
        active = _ACTIVE_FS_TRACE.get()
        if active is not None:
            if isinstance(path, (str, os.PathLike)):
                text = os.fspath(path)
                if text.startswith(active[0]) or kwargs.get("dir_fd") is not None:
                    active[1].append((kind, text))
            elif isinstance(path, int):
                active[1].append((kind, f"fd:{path}"))
        return fn(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: _record_stat("os.stat", real_stat, p, *a, **kw))
    monkeypatch.setattr(os, "lstat", lambda p, *a, **kw: _record_stat("os.lstat", real_lstat, p, *a, **kw))
    token = _ACTIVE_FS_TRACE.set((prefix, events))
    try:
        yield events
    finally:
        _ACTIVE_FS_TRACE.reset(token)


def _store_for(tmp_path: Path, owner_rel: str) -> tuple[Path, LocalStore]:
    owner_root = tmp_path.resolve() / "owners" / owner_rel
    db_path = owner_root / "workspace/runtime/workspaces/ws-105/local_store/local.db"
    return owner_root, LocalStore(db_path, _managed_owner_root=owner_root)


def _all_files_under(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return sorted(p for p in directory.rglob("*") if p.is_file() or p.is_symlink())


@pytest.mark.parametrize("owner_rel", OWNERS)
def test_short_turn_zero_body_files_and_call_count_under_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_rel: str,
) -> None:
    owner_root, store = _store_for(tmp_path, owner_rel)
    retention_json = owner_root / "retention.json"
    retention_json.write_text(
        json.dumps({"maintenance_enabled": True, "audit_days": 30, "legal_hold": False}),
        encoding="utf-8",
    )
    retention_json.chmod(0o600)
    # 预热一次 events.jsonl 使计量聚焦于稳态单问（与网关稳态一致）
    store.record_event("warmup_ready", payload={"ok": True})
    files_before = set(_all_files_under(owner_root))

    def _idle_probe() -> bool:
        raw = retention_json.read_bytes()
        return not json.loads(raw).get("legal_hold", False)

    budget = StorageLaneBudget(max_items=64, max_bytes=1024 * 1024, deadline=time.monotonic() + 30.0)
    with sqlite_connection_scope(enabled=True):
        # 预借一次本轮作用域连接，模拟网关同一问内的 local.db 作用域加上本模块全部记录与维护调用
        with _count_owner_fs_calls(monkeypatch, owner_root) as fs_calls:
            u_msg = store.upsert_record(
                source_type="conversation_message",
                source_id="msg-user-1",
                title="你好",
                content="你好，帮我查一下今天日程\r\n第二行",
                metadata={"role": "user", "thread_id": "t1", "message_id": "m1"},
            )
            req_in = store.log_record(
                source_type="gateway_request",
                source_id="gwreq-1",
                title="gateway processing",
                content='{"prompt":"你好"}',
                metadata={"status": "processing"},
                event_type="gateway_request_processing",
            )
            a_msg = store.upsert_record(
                source_type="conversation_message",
                source_id="msg-asst-1",
                title="回复",
                content="🙂" * PREVIEW_CHARS,
                metadata={"role": "assistant", "thread_id": "t1", "message_id": "m2"},
            )
            req_done = store.log_record(
                source_type="gateway_request",
                source_id="gwreq-1",
                title="gateway completed",
                content='{"reply":"好的"}',
                metadata={"status": "completed", "completed_at": time.time()},
                event_type="gateway_request_completed",
            )
            prune_res = shadow_rebuild.prune_expired_shadow_backups(
                store.db_path,
                budget=budget,
                cursor={},
                is_idle=_idle_probe,
                directory_page=directory_page,
            )
            auto_res = shadow_rebuild.automatic_shadow_rebuild_step(
                store.db_path,
                min_free_page_ratio=0.25,
                deadline=time.monotonic() + 30.0,
                is_idle=lambda: True,
                owner_root=owner_root,
            )
            loaded = store.get_record(u_msg.id)
            hits = store.search("日程")

    assert prune_res["complete"] is True and prune_res["removed"] == 0
    assert auto_res["performed"] is False and auto_res["reason"] == "shadow_background_below_size"
    assert loaded is not None and loaded.content == "你好，帮我查一下今天日程\n第二行"
    assert loaded.content_path == ""
    assert [h.id for h in hits] == [u_msg.id]
    assert hits[0].content == "你好，帮我查一下今天日程\n第二行"
    assert store.get_record(a_msg.id).content == "🙂" * PREVIEW_CHARS
    assert store.get_record(req_done.id).content == '{"reply":"好的"}'
    assert req_in.id == req_done.id

    # 短正文不写任何 txt、不建任何 .lock（含 files/ 下与 .derived-records.lock / .rebuild-control.lock）
    assert _all_files_under(store.files_dir) == []
    new_files = sorted(
        p.relative_to(owner_root).as_posix()
        for p in (set(_all_files_under(owner_root)) - files_before)
        if not p.name.endswith(("-wal", "-shm"))
    )
    assert new_files == [], f"短正文单问不应新增文件，实际新增: {new_files}"
    assert len(fs_calls) <= MAX_TURN_LOCAL_STORE_FS_CALLS_COUNT, (
        f"单问文件系统调用次数超限: {len(fs_calls)} > {MAX_TURN_LOCAL_STORE_FS_CALLS_COUNT}; 明细={fs_calls}"
    )

    # 验证记录与正文在同一 SQLite 事务内原子回滚
    def _boom(*_a, **_kw):
        raise RuntimeError("simulated event failure before commit")

    with monkeypatch.context() as m:
        m.setattr(store, "_record_upsert_event", _boom)
        with pytest.raises(RuntimeError, match="simulated event failure"):
            store.upsert_record(
                source_type="note",
                source_id="atomic-rollback",
                title="atomic",
                content="不应半提交进 ls_body",
            )
    rolled_id = store.make_record_id("note", "atomic-rollback")
    with store._connection() as conn:
        assert conn.execute("SELECT 1 FROM records WHERE id=?", (rolled_id,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM ls_body_revision WHERE record_id=?", (rolled_id,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM ls_body WHERE record_id=?", (rolled_id,)).fetchone() is None


@pytest.mark.parametrize("owner_rel", OWNERS)
def test_db_first_read_order_and_legacy_txt_fallback(tmp_path: Path, owner_rel: str) -> None:
    _, store = _store_for(tmp_path, owner_rel)
    # 1. 构造两条老版本遗留 txt 数据（一条分桶 txt、一条旧平铺 txt，均无 ls_body 行）
    sharded_id = store.make_record_id("note", "legacy-sharded")
    flat_id = store.make_record_id("note", "legacy-flat")
    sharded_file = store._content_file(sharded_id)
    sharded_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    sharded_text = "老版本分桶正文 legacy_sharded_token"
    sharded_file.write_text(sharded_text, encoding="utf-8")
    sharded_file.chmod(0o600)

    flat_file = store._legacy_content_file(flat_id)
    flat_text = "老版本平铺正文 legacy_flat_token"
    flat_file.write_text(flat_text, encoding="utf-8")
    flat_file.chmod(0o600)

    now = time.time()
    with store._connection() as conn:
        for rid, sid, path, body in (
            (sharded_id, "legacy-sharded", store._stored_path(sharded_file), sharded_text),
            (flat_id, "legacy-flat", store._stored_path(flat_file), flat_text),
        ):
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            conn.execute(
                """INSERT INTO records(id, source_type, source_id, title, content_path, content_hash,
                   content_preview, metadata_json, visibility, created_at, updated_at)
                   VALUES(?, 'note', ?, ?, ?, ?, ?, '{}', 'private', ?, ?)""",
                (rid, sid, sid, path, digest, body[:PREVIEW_CHARS], now, now),
            )
            store._replace_fts_row(conn, rid, sid, body)
        conn.commit()

    # 库里没有正文时回退读老 txt
    got_sharded = store.get_record(sharded_id)
    got_flat = store.get_record(flat_id)
    assert got_sharded is not None and got_sharded.content == sharded_text
    assert got_flat is not None and got_flat.content == flat_text
    assert [r.id for r in store.search("legacy_sharded_token")] == [sharded_id]
    assert [r.id for r in store.search("legacy_flat_token")] == [flat_id]
    assert store.record_matches(LocalRecordInput("note", "legacy-sharded", "legacy-sharded", sharded_text, record_id=sharded_id))
    assert store.missing_content_files() == []

    # 2. 新短正文写入后：即使磁盘上人为塞入陈旧同名 txt，读取顺序也是“先库”，绝不读陈旧 txt
    updated = store.upsert_record(
        source_type="note",
        source_id="legacy-sharded",
        title="legacy-sharded",
        content="库内最新短正文 db_wins_token",
    )
    assert not sharded_file.exists(), "老分桶 txt 被新库内短正文替代后应清理"
    sharded_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    sharded_file.write_text("磁盘陈旧脏副本 stale_disk_copy", encoding="utf-8")
    sharded_file.chmod(0o600)

    read_after = store.get_record(updated.id)
    assert read_after is not None and read_after.content == "库内最新短正文 db_wins_token"
    assert read_after.content_path == ""
    assert store.search("db_wins_token")[0].content == "库内最新短正文 db_wins_token"
    assert store.record_matches(
        LocalRecordInput("note", "legacy-sharded", "legacy-sharded", "库内最新短正文 db_wins_token", record_id=updated.id)
    )
    assert not store.record_matches(
        LocalRecordInput("note", "legacy-sharded", "legacy-sharded", "磁盘陈旧脏副本 stale_disk_copy", record_id=updated.id)
    )


@pytest.mark.parametrize("owner_rel", OWNERS)
def test_long_body_digest_immutable_lockless_and_refcounted_cleanup(
    tmp_path: Path, owner_rel: str,
) -> None:
    _, store = _store_for(tmp_path, owner_rel)
    long_a = "长正文甲_digest_alpha_" + ("甲" * PREVIEW_CHARS)
    long_b = "长正文乙_digest_beta_" + ("乙" * PREVIEW_CHARS)
    sha_a = hashlib.sha256(long_a.encode("utf-8")).hexdigest()
    sha_b = hashlib.sha256(long_b.encode("utf-8")).hexdigest()
    expected_a = store.files_dir / sha_a[:2] / f"{sha_a}.txt"
    expected_b = store.files_dir / sha_b[:2] / f"{sha_b}.txt"

    r1 = store.upsert_record(source_type="doc", source_id="d1", title="长文1", content=long_a)
    assert expected_a.is_file()
    assert expected_a.read_text(encoding="utf-8") == long_a
    assert r1.content_path == f"files/{sha_a[:2]}/{sha_a}.txt"
    # 严禁任何 .lock 旁件或路由锁文件
    lock_files = [p for p in _all_files_under(store.root) if ".lock" in p.name and p.is_relative_to(store.files_dir)]
    assert lock_files == []
    assert not (store.root / ".files.dir-routing.json.lock").exists()

    # 相同长正文写第二次：文件名即摘要，写一次不改（inode 不变）
    ino_before = expected_a.lstat().st_ino
    r2 = store.upsert_record(source_type="doc", source_id="d2", title="长文2同内容", content=long_a)
    assert expected_a.lstat().st_ino == ino_before
    assert r2.content_path == r1.content_path

    # 删除其中一条引用：共享摘要文件必须保留，另一条仍能完整读取
    assert store.delete_record(r1.id) is True
    assert expected_a.is_file()
    assert store.get_record(r2.id).content == long_a
    assert [p for p in _all_files_under(store.files_dir) if ".lock" in p.name] == []

    # 长文改另一长文：无其他引用的旧摘要文件清理，切换为新摘要文件
    r2_b = store.upsert_record(source_type="doc", source_id="d2", title="长文2改", content=long_b)
    assert r2_b.id == r2.id
    assert not expected_a.exists()
    assert expected_b.is_file()
    assert store.get_record(r2.id).content == long_b

    # 长文改短文：迁入 local.db，旧摘要文件清理；再删短文无残留
    r2_short = store.upsert_record(source_type="doc", source_id="d2", title="长文2缩成短文", content="缩回短文_short_now")
    assert not expected_b.exists()
    assert store.get_record(r2_short.id).content == "缩回短文_short_now"
    assert store.delete_record(r2_short.id) is True
    assert store.get_record(r2_short.id) is None
    assert _all_files_under(store.files_dir) == []


# 函数用途: 一次准备就用完后台时间片时，人工重建仍能接完旧任务并再建一轮。
@pytest.mark.parametrize("owner_rel", OWNERS)
def test_manual_fts_rebuild_finishes_after_expired_background_slice(tmp_path, monkeypatch, owner_rel):
    _, store = _store_for(tmp_path, owner_rel)
    records = store.upsert_records([
        LocalRecordInput("note", str(n), "归档", f"searchbody{n}") for n in range(2000)
    ])
    # 每次读钟都已跨过 250 毫秒，确定性覆盖复制、校验和退休清理。
    module_clock(monkeypatch, maintenance, monotonic=count(0.0, 1.0).__next__)
    step = store.rebuild_fts_step(start_new=True)
    assert step["status"] == "partial" and not step["progressed"] and step["copied"] == 0
    assert store.rebuild_fts() == len(records)
    with store._connection() as conn:
        assert conn.execute("SELECT job_id FROM maintenance_fts_job").fetchone()[0] == step["job_id"]
    assert store.rebuild_fts() == len(records)
    assert [row.id for row in store.search("searchbody1999")] == [records[-1].id]


def test_search_doctor_rebuild_shadow_and_user_delete_parity(tmp_path: Path) -> None:
    _, store = _store_for(tmp_path, OWNERS[1])
    old_cutoff = time.time() - DERIVED_RECORD_TTL_SECONDS - 3600.0
    short_keep = store.upsert_record(
        source_type="memory", source_id="m-short", title="记忆短文", content="保留短记忆 parity_short_kw",
    )
    long_body = "保留长记忆 parity_long_kw " + ("长" * PREVIEW_CHARS)
    long_keep = store.upsert_record(
        source_type="memory", source_id="m-long", title="记忆长文", content=long_body,
    )
    exp_short = store.upsert_record(
        source_type="gateway_request",
        source_id="old-short",
        title="过期短派生",
        content="过期短正文 expired_short_kw",
        metadata={"status": "completed", "completed_at": old_cutoff - 10},
    )
    shared_exp_long = "过期共享长文 expired_long_kw " + ("享" * PREVIEW_CHARS)
    exp_long_1 = store.upsert_record(
        source_type="gateway_request",
        source_id="old-long-1",
        title="过期长派生1",
        content=shared_exp_long,
        metadata={"status": "completed", "completed_at": old_cutoff - 10},
    )
    active_long_2 = store.upsert_record(
        source_type="gateway_request",
        source_id="active-long-2",
        title="活跃同文长派生2",
        content=shared_exp_long,
        metadata={"status": "running"},
    )
    with store._connection() as conn:
        for rid in (exp_short.id, exp_long_1.id):
            conn.execute(
                "UPDATE records SET created_at=?, updated_at=? WHERE id=?",
                (old_cutoff - 20, old_cutoff - 10, rid),
            )
        aged_short_row = conn.execute("SELECT * FROM records WHERE id=?", (exp_short.id,)).fetchone()
        from agent_py_agent.agent.local_storage.body_chunks import write_stored_body_in
        write_stored_body_in(conn, aged_short_row, "过期短正文 expired_short_kw")
        conn.commit()

    assert store.missing_content_files() == []
    assert [r.id for r in store.search("parity_short_kw")] == [short_keep.id]
    assert [r.id for r in store.search("parity_long_kw")] == [long_keep.id]

    # FTS 重建（全量 + 分步）与影子库重建保持结果一致
    assert store.rebuild_fts() == 5
    step = store.rebuild_fts_step(max_rows=2, start_new=True)
    while step["status"] != "complete":
        step = store.rebuild_fts_step(max_rows=2)
    assert step["copied"] == 5

    # 强制转回 auto_vacuum=NONE 验证 shadow_rebuild_to_incremental 能完整读取库内短文与摘要长文
    with store._connection() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    raw_conn = sqlite3.connect(store.db_path)
    try:
        raw_conn.execute("PRAGMA journal_mode=DELETE")
        raw_conn.execute("PRAGMA auto_vacuum=NONE")
        raw_conn.execute("VACUUM")
        raw_conn.execute("PRAGMA journal_mode=WAL")
    finally:
        raw_conn.close()
    rebuilt = store.shadow_rebuild_to_incremental()
    assert rebuilt["performed"] is True and rebuilt["status"] == "switched"
    assert store.get_record(short_keep.id).content == "保留短记忆 parity_short_kw"
    assert store.get_record(long_keep.id).content == long_body
    assert [r.id for r in store.search("parity_short_kw")] == [short_keep.id]
    assert [r.id for r in store.search("parity_long_kw")] == [long_keep.id]
    assert store.missing_content_files() == []

    # TTL 清理：清理过期短文（连同 ls_body）与过期长文，保留仍被 active_long_2 共享的摘要文件
    pruned = store.prune_derived_records(now=time.time(), protected_refs=())
    assert set(pruned["deleted_ids"]) == {exp_short.id, exp_long_1.id}
    assert store.get_record(exp_short.id) is None
    with store._connection() as conn:
        assert conn.execute("SELECT 1 FROM ls_body_revision WHERE record_id=?", (exp_short.id,)).fetchone() is None
    assert store.get_record(active_long_2.id).content == shared_exp_long
    assert store.missing_content_files() == []

    # reset 清空全部库内正文与磁盘长正文
    store.reset(remove_content_files=True)
    assert store.count_records() == 0
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ls_body_revision").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM ls_body").fetchone()[0] == 0
    assert _all_files_under(store.files_dir) == []


def test_export_back_restores_txt_for_1208_readers(tmp_path: Path) -> None:
    owner_root, store = _store_for(tmp_path, OWNERS[0])
    s1 = store.upsert_record(
        source_type="note", source_id="s1", title="短文一", content="导回短正文一 rollback_1208_one\r\n带换行",
    )
    s2 = store.upsert_record(
        source_type="note", source_id="s2", title="短文二", content="导回短正文二 rollback_1208_two",
    )
    long_text = "导回长正文 rollback_1208_long " + ("长" * PREVIEW_CHARS)
    l1 = store.upsert_record(
        source_type="note", source_id="l1", title="长文一", content=long_text,
    )
    assert not store._content_file(s1.id).exists()
    assert not store._content_file(s2.id).exists()

    # 验证正向清单导回（short_body_export.export_workspace）覆盖激活前已写进库的短文及激活后前台新写的短文
    cursor = {"epoch": "ep-105", "pending": None}
    with store._connection() as conn:
        inventory.start(conn, cursor)
        schema._write_local_state(conn, SHORT_BODY_CURSOR, json.dumps(cursor, sort_keys=True))
        conn.commit()
    # 激活后无票前台更新 s2、新增 s3
    s2_new = store.upsert_record(
        source_type="note", source_id="s2", title="短文二更新", content="激活后更新短正文 rollback_1208_two_v2",
    )
    s3 = store.upsert_record(
        source_type="note", source_id="s3", title="短文三新增", content="激活后新增短正文 rollback_1208_three",
    )
    with store._connection() as conn:
        witness = short_body_export.workspace_value(store.db_path, conn)
    ws = SimpleNamespace(
        key=short_body_export.workspace_key(owner_root, store.db_path),
        revision=1,
        value=witness,
    )
    exported = short_body_export.export_workspace(
        owner_root, ws, "tok" + "0" * 61, epoch="ep-105", verify_only=False,
    )
    assert exported["restored"] == 3
    short_body_export.export_workspace(
        owner_root, ws, "tok" + "0" * 61, epoch="ep-105", verify_only=True, lowered=True, cleanup=True,
    )

    for rec, expected_bytes in (
        (s1, "导回短正文一 rollback_1208_one\r\n带换行".encode()),
        (s2_new, "激活后更新短正文 rollback_1208_two_v2".encode()),
        (s3, "激活后新增短正文 rollback_1208_three".encode()),
    ):
        txt_path = store._content_file(rec.id)
        assert txt_path.is_file() and txt_path.read_bytes() == expected_bytes

    # 同时验证未走 K2a 激活的独立库离线一键导回入口 export_local_store_bodies
    _, plain_store = _store_for(tmp_path / "plain", OWNERS[1])
    p_short = plain_store.upsert_record(
        source_type="note", source_id="p1", title="独立短文", content="独立导回 plain_1208_kw",
    )
    assert not plain_store._content_file(p_short.id).exists()
    plain_export = short_body_export.export_local_store_bodies(plain_store.db_path, clear_db_bodies=True)
    assert plain_export["restored"] == 1
    assert plain_store._content_file(p_short.id).read_text(encoding="utf-8") == "独立导回 plain_1208_kw"

    # 若测试机仓库含 1208 (155d6e71a) 对象，直接启动真实 1208 子进程验证搜索、读取与体检全部通过
    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / ".git").exists() and subprocess.run(
        ["git", "cat-file", "-e", f"{RELEASE_1208}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
    ).returncode == 0:
        tree_1208 = tmp_path / "release-1208"
        tree_1208.mkdir()
        bundle = tree_1208 / "1208.tar"
        with bundle.open("wb") as handle:
            subprocess.run(
                [
                    "git", "archive", "--format=tar", RELEASE_1208,
                    "agent_py_agent/__init__.py", "agent_py_agent/agent",
                    "agent_py_agent/cli", "agent_py_agent/config",
                    "agent_py_agent/vendor", "pyproject.toml",
                ],
                cwd=repo_root,
                stdout=handle,
                check=True,
            )
        with tarfile.open(bundle, "r:") as archive:
            archive.extractall(tree_1208, filter="data")
        bundle.unlink()
        check_1208 = (
            "import sys; from pathlib import Path; "
            "from agent_py_agent.agent.local_storage import LocalStore; "
            "s = LocalStore(Path(sys.argv[1])); "
            "assert s.missing_content_files() == [], s.missing_content_files(); "
            "assert 'rollback_1208_one' in s.get_record(sys.argv[2]).content; "
            "assert any(h.id == sys.argv[3] for h in s.search('rollback_1208_two_v2')); "
            "assert any(h.id == sys.argv[4] for h in s.search('rollback_1208_long')); "
            "p = LocalStore(Path(sys.argv[5])); "
            "assert p.missing_content_files() == [] and p.search('plain_1208_kw')[0].id == sys.argv[6]"
        )
        proc = subprocess.run(
            [
                sys.executable, "-X", "gil=0", "-c", check_1208,
                str(store.db_path), s1.id, s2_new.id, l1.id,
                str(plain_store.db_path), p_short.id,
            ],
            cwd=tree_1208,
            env={**os.environ, "PYTHONPATH": str(tree_1208)},
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert proc.returncode == 0, proc.stderr


def test_log_record_and_batch_upsert_single_tx_and_history_index_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 log_record 单事务合写、upsert_records 批量合写以及 history_index 批写入路径。"""
    import agent_py_agent.agent.local_storage.events as events_mod
    from agent_py_agent.agent.conversation.history_index import ensure_thread_history_indexed
    from agent_py_agent.agent.local_storage.records import LocalRecordInput

    _, store = _store_for(tmp_path, OWNERS[0])
    store.record_event("warmup", payload={"ok": True})

    jsonl_lock_calls = 0
    real_locked = events_mod.locked_json_path

    def _counting_lock(path, *args, **kwargs):
        nonlocal jsonl_lock_calls
        if Path(path) == store.events_path:
            jsonl_lock_calls += 1
        return real_locked(path, *args, **kwargs)

    monkeypatch.setattr(events_mod, "locked_json_path", _counting_lock)

    # 1. log_record: records + ls_body + FTS + 2 条 events 在单次锁与单次 JSONL 追加内完成
    before_lines = len(store.events_path.read_text(encoding="utf-8").splitlines())
    logged = store.log_record(
        source_type="gateway_request",
        source_id="batch-gw-1",
        title="合事务日志",
        content='{"prompt":"合事务验证"}',
        metadata={"status": "completed"},
        event_type="gateway_request_completed",
    )
    assert jsonl_lock_calls == 1
    after_lines = len(store.events_path.read_text(encoding="utf-8").splitlines())
    assert after_lines == before_lines + 2
    assert store.get_record(logged.id).content == '{"prompt":"合事务验证"}'

    # 2. upsert_records: 5 条短正文合入单次锁与单次 JSONL 追加，零磁盘正文文件
    jsonl_lock_calls = 0
    batch_inputs = [
        LocalRecordInput(
            source_type="conversation_message",
            source_id=f"batch-msg-{i}",
            title=f"批量消息 {i}",
            content=f"批量短正文 batch_kw_{i}",
            metadata={"role": "user", "thread_id": "t-batch", "message_id": f"bm-{i}"},
        )
        for i in range(5)
    ]
    results = store.upsert_records(batch_inputs)
    assert len(results) == 5
    assert jsonl_lock_calls == 1
    assert list(store.files_dir.rglob("*")) == []
    assert store.get_record(results[3].id).content == "批量短正文 batch_kw_3"
    assert [h.id for h in store.search("batch_kw_4")] == [results[4].id]

    # 3. ensure_thread_history_indexed: 多条会话消息通过 upsert_records 合并落库
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.store import ConversationStore

    conv_store = ConversationStore(tmp_path / "conv_batch")
    thread = conv_store.threads.create(title="sync-test")
    for i in range(4):
        conv_store.messages.append(
            {
                "thread_id": thread.thread_id,
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"历史同步消息 hist_sync_{i}",
            }
        )
    jsonl_lock_calls = 0
    ensure_thread_history_indexed(SimpleNamespace(local_store=store), conv_store, thread.thread_id)
    assert jsonl_lock_calls == 1
    assert len(store.search("hist_sync_2")) == 1


def test_mid_write_sigkill_preserves_consistency_and_retry_no_duplicates(tmp_path: Path) -> None:
    """模拟写到一半被 SIGKILL 强杀：已提交记录不丢、未提交记录不留半写、重试无重复。"""
    import signal

    owner_root, store = _store_for(tmp_path, OWNERS[0])
    baseline = store.upsert_record(
        source_type="conversation_message",
        source_id="kill-baseline-1",
        title="强杀前基线",
        content="强杀前已提交正文 kill_baseline_kw",
    )

    child_code = "\n".join([
        "import os, signal, sys",
        "from pathlib import Path",
        "from agent_py_agent.agent.local_storage import LocalStore",
        "db = Path(sys.argv[1])",
        "owner = Path(sys.argv[2])",
        "s = LocalStore(db, _managed_owner_root=owner)",
        "def boom(*a, **kw):",
        "    os.kill(os.getpid(), signal.SIGKILL)",
        "s._record_events = boom",
        "s.log_record(source_type='gateway_request', source_id='killed-mid-2', title='中途强杀', content='不应落库半写正文', event_type='gateway_request_processing')",
    ])
    proc = subprocess.run(
        [sys.executable, "-X", "gil=0", "-c", child_code, str(store.db_path), str(owner_root)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == -signal.SIGKILL

    reopened = LocalStore(store.db_path, _managed_owner_root=owner_root)
    killed_id = reopened.make_record_id("gateway_request", "killed-mid-2")
    assert reopened.get_record(baseline.id).content == "强杀前已提交正文 kill_baseline_kw"
    assert reopened.get_record(killed_id) is None
    with reopened._connection() as conn:
        assert conn.execute("SELECT 1 FROM records WHERE id=?", (killed_id,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM ls_body_revision WHERE record_id=?", (killed_id,)).fetchone() is None
        assert conn.execute("SELECT 1 FROM ls_body WHERE record_id=?", (killed_id,)).fetchone() is None
    assert reopened.missing_content_files() == []

    # 强杀后重试同一记录，无重复、可检索、可读取
    retried = reopened.log_record(
        source_type="gateway_request",
        source_id="killed-mid-2",
        title="中途强杀重试",
        content="重试成功正文 kill_retry_kw",
        event_type="gateway_request_processing",
    )
    assert retried.id == killed_id
    assert reopened.get_record(killed_id).content == "重试成功正文 kill_retry_kw"
    assert [h.id for h in reopened.search("kill_retry_kw")] == [killed_id]
    with reopened._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM ls_body_revision").fetchone()[0] == 2

