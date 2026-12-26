"""旧会话很多时，发现一页只读一次调度库，未改变的事实不重写。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_gateway_cold_wake_slices import _context, _homes

KEPT_VIEW = False


# 函数用途: 已完成来源恢复的网关，过往到期行留在同一张索引里。
@contextmanager
def _gateway(root, count):
    context = _context(root)
    context.paths = SimpleNamespace(root=root / "gateway")
    hints = loops._OwnerWakeHints(context)
    try:
        homes = list(_homes(root, 16))
        owners = [("feishu", "user", home.name) for home in homes]
        scheduled = time.time() + 86400
        with closing(sqlite3.connect(hints.due_index.path)) as db, db:
            db.executemany(
                "INSERT INTO scheduler_due_owners(provider,owner_kind,owner_id,next_due_at,updated_at) VALUES(?,?,?,?,?)",
                (("feishu", "user", f"past-{i}", scheduled, scheduled) for i in range(count)),
            )
            db.execute("INSERT INTO scheduler_due_owners(provider,owner_kind,owner_id,next_due_at,updated_at) "
                       "VALUES(?,?,?,?,?)", (*owners[-1], scheduled, scheduled))
        hints.due_index.settle_source_owner({"provider": "local", "kind": "main", "id": "main"}, {"jobs": {}})
        hints.due_index.mark_source_discovery_complete()
        yield hints, owners, scheduled
    finally:
        hints.close()


# 函数用途: 只计调度索引的实际只读打开，核对生产查询没有逐行扫历史或另行排序。
def test_one_verified_source_snapshot_per_page(tmp_path, monkeypatch):
    results = []
    for count in (5_000, 50_000):
        with _gateway(tmp_path / str(count), count) as (hints, owners, scheduled), monkeypatch.context() as patch:
            queries, opened = [], []
            original = hints.due_index._read_connection

            # 函数用途: 在原只读租期内记录成功执行的 SELECT。
            @contextmanager
            def read(*, deadline=None):
                with original(deadline=deadline) as db:
                    opened.append(db)
                    db.set_trace_callback(queries.append)
                    try:
                        yield db
                    finally:
                        db.set_trace_callback(None)

            patch.setattr(hints.due_index, "_read_connection", read)
            patch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 60_000)
            page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
            assert page.scanned == len(owners) and not hints.discovery._sweep_failed
            assert hints._armed[owners[-1], "scheduler_due"] == scheduled
            results.append(len(opened))
            with original() as db:
                plans = {row[3] for sql in queries if sql.startswith("SELECT") and "scheduler_due" in sql
                         for row in db.execute("EXPLAIN QUERY PLAN " + sql)}
            assert any("SEARCH scheduler_due_owners" in plan for plan in plans)
            assert all("SCAN scheduler_due_" not in plan and "TEMP B-TREE" not in plan for plan in plans)
    print("due-opens", results, sorted(plans))
    assert results == [1, 1]


# 函数用途: 已核对的一页不改库。外部写来的新事实不能被迟到的旧页抹掉，但下次核对仍能修正。
def test_same_page_is_read_only_and_rechecks_external_hints(tmp_path):
    from agent_py_agent.agent.owner_activity_index import next_hint_revision

    writes = []
    for count in (200, 2_000):
        with _gateway(tmp_path / str(count), count) as (hints, owners, _):
            index = hints.index
            owners[0] = ("local", "main", "main")
            index.note_facts_page([(("feishu", "user", f"past-{i}"), False, False) for i in range(count)],
                                  revision=next_hint_revision())
            rows = [(owner, False, i % 2 == 0) for i, owner in enumerate(owners)]
            index.note_facts_page(rows, revision=next_hint_revision())
            looks = discovery._QuietLooks(owners, None, next_hint_revision())
            looks.rows.update((key, "soft" if soft else "none") for key, _, soft in rows)
            with closing(sqlite3.connect(index.path)) as reader:
                before = reader.execute("PRAGMA data_version").fetchone()[0]
                hints.discovery._note_quiet_facts(looks)
                writes.append(reader.execute("PRAGMA data_version").fetchone()[0] - before)
            newer = next_hint_revision()
            index.note_facts(owners[-1], True, False, revision=newer)
            hints.discovery._note_quiet_facts(looks)
            assert index.row(owners[-1])["hard_facts"] == 1
            looks.revision = next_hint_revision()
            hints.discovery._note_quiet_facts(looks)
            assert index.row(owners[-1])["hard_facts"] == 0
            assert not hints.discovery._sweep_failed
    print("activity-commits", writes)
    assert writes == [0, 0]


# 函数用途: 生成原子发布的已关关联，任务状态放在真实工作区目录外的旧账本位置。
def _links(home, count):
    folder = home / "workspace/runtime/workspaces/default/conversations/tasks"
    folder.mkdir(parents=True, exist_ok=True)
    (home / "tasks").mkdir(exist_ok=True)
    for number in range(count):
        key = f"srun_{number:05}"
        (folder / f"{key}.json").write_text('{"task_id":"' + key + '","status":"completed"}')
    return folder


# 函数用途: 走完一轮有界任务分页，未决页不能算作已经读完。
def _finish_links(home):
    for _ in range(128):
        found = discovery._has_unfinished_task_ledger(home)
        if found is not None:
            return found
    raise AssertionError("任务发现没有走到末页")


# 函数用途: 真实计量按路径打开关联、枚举页和元数据调用，冷启动后仍能利用上次的终态证明。
def test_closed_links_once_then_new_work_after_restart(tmp_path, monkeypatch):
    from collections import OrderedDict
    from pathlib import Path

    from agent_py_agent.agent.common import cache_freshness

    clock = SimpleNamespace(time=lambda: time.time() + 10, monotonic=time.monotonic, time_ns=lambda: time.time_ns() + 10**10)
    monkeypatch.setattr(cache_freshness, "time", clock)
    monkeypatch.setattr(discovery, "time", clock)
    costs = []
    for bucket in ("local/main", "providers/feishu/users/people"):
        for count in (200, 2_000):
            home = tmp_path / str(count) / "owners" / bucket
            folder = _links(home, count)
            assert _finish_links(home) is False
            reads, listed, metadata = [], [], []
            raw, metadata_of, native = discovery.read_bytes_beneath, Path.lstat, discovery.directory_page

            # 函数用途: 只收会话关联正文的读取次数。
            def read(parent, parts, *, max_bytes):
                if parts[-2] == "tasks":
                    reads.append(parts[-1])
                return raw(parent, parts, max_bytes=max_bytes)

            # 函数用途: 除目录页以外，逐个看文件时间也计入开销。
            def stat(path):
                if path.parent == folder:
                    metadata.append(path.name)
                return metadata_of(path)

            # 函数用途: 覆盖原生目录游标，避免只计 Python scandir。
            def page(root, parts, cursor, limit, *, require_dir_fd):
                if parts[-1] == "tasks":
                    listed.append(parts)
                return native(root, parts, cursor, limit, require_dir_fd=require_dir_fd)

            with monkeypatch.context() as patch:
                patch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
                patch.setattr(discovery, "read_bytes_beneath", read)
                patch.setattr(Path, "lstat", stat)
                patch.setattr(discovery, "directory_page", page)
                assert _finish_links(home) is False
            costs.append((len(reads), len(listed), len(metadata)))
            (folder / "bad.json").write_text("{")
            state = home / "tasks/2026-12-24/later/work/state.json"
            state.parent.mkdir(parents=True)
            state.write_text('{"task_id":"later","status":"RUNNING"}')
            staged = home / "staged"
            staged.write_text('{"task_id":"later","status":"active","task_path":"tasks/2026-12-24/later"}')
            staged.replace(folder / "later.json")
            with monkeypatch.context() as patch:
                patch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
                assert _finish_links(home) is True
    print("closed-links", costs)
    assert costs == [(0, 0, 0)] * len(costs)


# 函数用途: 读完一页后丢掉进程内所有位置，下一次从已签收的游标接续；损坏的结束位不可冒充完整。
def test_interrupted_link_page_and_damaged_receipt(tmp_path, monkeypatch):
    import json
    from collections import OrderedDict

    from agent_py_agent.agent.common import cache_freshness

    clock = SimpleNamespace(time=lambda: time.time() + 10, monotonic=time.monotonic, time_ns=lambda: time.time_ns() + 10**10)
    monkeypatch.setattr(cache_freshness, "time", clock)
    monkeypatch.setattr(discovery, "time", clock)
    costs = []
    for count in (200, 2_000):
        home = tmp_path / str(count) / "owners/local/main"
        folder = _links(home, count)
        visited = []
        real = discovery._active_discovery_link

        # 函数用途: 记录即使正文缓存已命中的检查。
        def visit(root, parts, read, *, scan=None):
            visited.append(parts[-1])
            return real(root, parts, read) if scan is None else real(root, parts, read, scan=scan)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "_active_discovery_link", visit)
            patch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            size = discovery.STORAGE_LANE_SLICE_ENTRIES
            read = discovery._RetirementRead(float("inf"), entries=size + 2)
            assert discovery._has_unfinished_task_ledger(home, read=read) is None
            assert len(visited) == size
            patch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            assert _finish_links(home) is False
            costs.append(len(visited) - len(set(visited)))
            assert len(set(visited)) == count
            receipt, = home.joinpath(*discovery._OWNER_SCAN_RECEIPT_DIR).glob("links-*.json")
            assert json.loads(receipt.read_text())["complete"] is True
            receipt.write_text("{")
            patch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            assert _finish_links(home) is False
            assert len(visited) == 2 * count
            assert json.loads(receipt.read_text())["complete"] is True
            visited.clear()
            patch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            (folder / "new.lock").touch()
            assert discovery._has_unfinished_task_ledger(home) is None
            (folder / "later.lock").touch()
            assert discovery._has_unfinished_task_ledger(home) is None
            assert len(set(visited)) > size
    print("links-replayed", costs)
    assert costs == [0, 0]
