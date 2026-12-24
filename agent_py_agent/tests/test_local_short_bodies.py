"""合成两种 owner：短正文只统计；另在从未有正文文件的数据库副本核验旧回退路径。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.session_search_tool import SessionSearchTool
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.local_storage import LocalRecordInput, LocalStore
from agent_py_agent.agent.local_storage.body_chunks import delete_stored_body_in
from agent_py_agent.agent.memory_archive.query.query_logic import (
    collect_gateway_payloads,
    local_hit_payload,
)
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_migration import foreground_activity


def _fixture(tmp_path, feishu=False):
    home = ensure_my_agent_home(tmp_path / "fixture")
    if feishu:
        owner = ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "example-user"))
        home = home_paths_with_owner(home, owner)
    db = home.owner_home_dir / "workspace/runtime/workspaces/main-01/local_store/local.db"
    return home, LocalStore(db)


def _materialize_legacy(store, row):
    path = store._content_file(row.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(row.content.encode("utf-8"))
    path.chmod(0o600)
    lock = path.with_suffix(".txt.lock")
    lock.write_bytes(b"")
    lock.chmod(0o600)
    stored = store._stored_path(path)
    with store._connection() as conn:
        delete_stored_body_in(conn, row.id)
        if row.content_path and row.content_path != stored:
            digest_file = store.root / row.content_path
            if digest_file.exists():
                digest_file.unlink()
        conn.execute("UPDATE records SET content_path=? WHERE id=?", (stored, row.id))
        conn.commit()
    return store.get_record(row.id)


def _row(store, source, content="needle 短文", *, status="done", legacy=True, **extra):
    row = store.upsert_record(source_type="gateway_request", source_id=source, title=source,
                              content=content, metadata={"status": status, **extra})
    return _materialize_legacy(store, row) if legacy else row


def _database_only(store, tmp_path):
    target = tmp_path / "separate" / "local.db"
    target.parent.mkdir()
    with store._connection() as source, closing(sqlite3.connect(target)) as output:
        source.backup(output)
    return LocalStore(target)


def _samples(home, store, *, age=8):
    now = datetime.fromtimestamp(time.time() + age * 86400, timezone.utc)
    cursor, samples = None, []
    for _ in range(96):
        result = owner_maintenance.sample_owner_short_bodies(home.owner_home_dir, store, now=now, cursor=cursor)
        if result["state"] in {"references_pending", "yielded"}:
            continue
        if result["state"] == "foreground":
            return []
        assert result["state"] in {"complete", "more"}, result
        samples.append({key: result[key] for key in ("checked", "matched", "matched_bytes")})
        if result["state"] == "complete":
            return samples
        cursor = result["cursor"]
    pytest.fail(f"未完成引用或分页：{result}")


def _ordinary_projection(home, store):
    # 先证明抽样本身不会新建大库投影，再单独让原维护创建。此夹具全在 30 日 TTL 以内。
    now = datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc)
    for _ in range(96):
        result = owner_maintenance.sample_owner_short_bodies(home.owner_home_dir, store, now=now)
        if result["state"] not in {"references_pending", "yielded"}:
            break
    assert result["state"] == "projection_pending"
    with store._connection() as conn:
        assert conn.execute("SELECT 1 FROM metadata WHERE key='derived_scan_cursor'").fetchone() is None
    cursor = None
    for _ in range(96):
        result = owner_maintenance._prune_local_store_derived_records(home.owner_home_dir, now=now, cursor=cursor)
        assert not result.get("deleted_ids")
        if not result.get("partial"):
            assert result["executed"]
            return
        cursor = result.get("cursor")
    pytest.fail(f"旧投影未完成：{result}")


def _session(store, query):
    outcome = SessionSearchTool(SimpleNamespace(local_store=store)).execute({"mode": "search", "query": query})
    assert outcome.ok
    return json.loads(outcome.output)


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("flat", [False, True])
def test_sample_preserves_files_and_database_only_copy_reads_same_text(tmp_path, feishu, flat):
    home, store = _fixture(tmp_path, feishu)
    content = "needle 短文\n" + "文" * (12000 - len("needle 短文\n"))
    item = _row(store, "gwreq-example", content)
    path = store.root / item.content_path
    if flat:
        # 旧版平铺夹具同时具有对应的正文锁。
        above = store._legacy_content_file(item.id)
        path.rename(above)
        path.with_suffix(".txt.lock").rename(above.with_suffix(".txt.lock"))
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("UPDATE records SET content_path=? WHERE id=?", (store._stored_path(above), item.id))
        path = above
    lock = path.with_suffix(".txt.lock")
    inodes = path.stat().st_ino, lock.stat().st_ino
    session = _session(store, "needle")
    assert session["count"] == 1 and store.search("needle")[0].content == content
    for _ in range(2):
        assert _samples(home, store) == [{"checked": 1, "matched": 1, "matched_bytes": len(content.encode())}]
        assert (path.stat().st_ino, lock.stat().st_ino) == inodes
        assert path.read_bytes() == content.encode()
    assert store.get_record(item.id).content_path == store._stored_path(path)

    copy = _database_only(store, tmp_path)
    hit = copy.get_record(item.id)
    assert hit.content == content and not hit.content_path
    assert copy.record_matches(LocalRecordInput(item.source_type, item.source_id, item.title,
                                               content, item.metadata, record_id=item.id))
    assert copy.search("needle")[0].content == content
    assert _session(copy, "needle") == session
    assert copy.missing_content_files() == []
    updated = _row(copy, item.source_id, "changed", legacy=False)
    assert not updated.content_path
    assert copy.get_record(item.id).content == "changed"
    assert path.read_text() == content


def test_only_full_preview_is_healthy_and_resume_uses_text(tmp_path):
    _, store = _fixture(tmp_path)
    short = _row(store, "gwreq-brief", "完整正文")
    long = _row(store, "gwreq-long", "文" * 12001)
    copy = _database_only(store, tmp_path)
    assert [row["id"] for row in copy.missing_content_files()] == [long.id]
    payload = local_hit_payload(copy.get_record(short.id))
    assert not payload["content_path"] and payload["content_preview"] == short.content
    gateway, = collect_gateway_payloads([payload], limit=1)
    assert not gateway["recommended_read_paths"] and gateway["content_preview"] == short.content


def test_excludes_uncertain_recent_referenced_and_inflight(tmp_path):
    home, store = _fixture(tmp_path)
    good = _row(store, "safe")
    protected = _row(store, "protected")
    hold = _row(store, "held-by-path")
    kept = [protected, hold, _row(store, "long", "文" * 12001), _row(store, "nul", "x\x00x"),
            _row(store, "dos", "x\r\ny"), _row(store, "bare-cr", "x\ry"),
            _row(store, "busy", status="running"), _row(store, "family", root_id="shared"),
            _row(store, "sibling", parent_id="shared", status="running"),
            _row(store, "notify", notification_pending=True), _row(store, "recent"),
            _row(store, "tail", "x "), _row(store, "decode", "x\ufffd"), _row(store, "recent-file")]
    # 独立旧格式样本：记录和正文的空白、解码结果或更新时间不一致。
    (store.root / kept[-3].content_path).write_bytes(b"x")
    (store.root / kept[-2].content_path).write_bytes(b"x\xff")
    now = time.time() + 8 * 86400
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE records SET updated_at=? WHERE source_id='recent'", (now - 3600,))
    os.utime(store.root / kept[-1].content_path, (now - 1200, now - 1200))
    state = home.owner_tasks_dir / "2026-03-12" / "example" / "work/state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"task_id": "example", "status": "RUNNING",
                                 "source_refs": [protected.id, str(store.root / hold.content_path)]}))
    pages = _samples(home, store)
    assert sum(page["checked"] for page in pages) == len(kept) + 1
    assert sum(page["matched"] for page in pages) == 1
    assert sum(page["matched_bytes"] for page in pages) == len(good.content.encode())
    assert all((store.root / item.content_path).is_file() for item in [good, *kept])


def test_idle_window_and_no_lock_retirement(tmp_path):
    home, store = _fixture(tmp_path)
    item = _row(store, "one")
    path = store.root / item.content_path
    assert _samples(home, store, age=6)[0]["matched"] == 0
    with foreground_activity():
        assert _samples(home, store) == []
    with locked_json_path(path):
        inode = path.with_suffix(".txt.lock").stat().st_ino
        assert _samples(home, store)[0]["matched"] == 1
    assert path.read_text() == item.content and path.with_suffix(".txt.lock").stat().st_ino == inode


def test_bounded_projection_excludes_linked_live_work_across_pages(tmp_path):
    home, store = _fixture(tmp_path)
    first = _row(store, "first")
    held = _row(store, "linked", root_id="chain")
    with store.connection_batch():
        for index in range(257):
            _row(store, f"padding-{index}", status="running")
    _row(store, "related", status="running", root_id="chain")
    last = _row(store, "last")
    _ordinary_projection(home, store)
    pages = _samples(home, store)
    assert len(pages) >= 3 and all(page["checked"] <= 128 for page in pages)
    assert sum(page["matched"] for page in pages) == 2
    assert all((store.root / item.content_path).is_file() for item in (first, held, last))


def test_doctor_pages_past_full_previews_at_identical_timestamps(tmp_path):
    _, store = _fixture(tmp_path)
    missing = _row(store, "first", "文" * 12001)
    with store.connection_batch():
        for i in range(129):
            _row(store, f"full-{i}", "已在库中")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE records SET updated_at=?", (time.time(),))
    copy = _database_only(store, tmp_path)
    assert [row["id"] for row in copy.missing_content_files(limit=1)] == [missing.id]


def test_no_implicit_sample_or_deletion_on_ordinary_maintenance(tmp_path):
    home, store = _fixture(tmp_path)
    row = _row(store, "old")
    path = store.root / row.content_path
    now = datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc)
    cursor = None
    for _ in range(96):
        result = owner_maintenance._prune_local_store_derived_records(home.owner_home_dir, now=now, cursor=cursor)
        assert "short_body_sample" not in result
        if not result.get("partial"):
            assert result["executed"] and result["deleted_ids"] == []
            break
        cursor = result.get("cursor")
    else:
        pytest.fail("维护未完成")
    assert path.read_text() == row.content and path.with_suffix(".txt.lock").is_file()
