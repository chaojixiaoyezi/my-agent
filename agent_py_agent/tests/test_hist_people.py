"""旧会话很多时，发现一页只读一次调度库，未改变的事实不重写。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_gateway_cold_wake_slices import _context, _homes

KEPT_VIEW = False


# 函数用途: 已完成来源恢复的网关，过往到期行留在同一张索引里。
@contextmanager
def _gateway(root, count, people=16):
    context = _context(root)
    context.paths = SimpleNamespace(root=root / "gateway")
    hints = loops._OwnerWakeHints(context)
    try:
        homes = list(_homes(root, people))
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


# 函数用途: 进程退出后重新建两张登记表的持有者。未改户不重做完整判定，停机期间的旧版写入必须先被看到。
def test_cold_start_rechecks_published_sources_before_skipping_work(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_activity_index as activity
    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.tests._old_release_trees import child, release_1208

    old = release_1208()
    costs = []
    for count in (200, 2_000):
        root = tmp_path / str(count)
        shift = 0
        clock = SimpleNamespace(time=lambda: time.time() + shift, monotonic=lambda: time.monotonic() + shift,
                                perf_counter=time.perf_counter, time_ns=lambda: time.time_ns() + int(1e9 * shift))
        for module in (discovery, activity, cache_freshness):
            monkeypatch.setattr(module, "time", clock)
        monkeypatch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 60_000)
        bucket = root / "owners/providers/feishu/users"
        with _gateway(root, count) as (hints, owners, _):
            for key in owners:
                folder = bucket / key[-1] / "data/scheduler"
                folder.mkdir(parents=True)
                (folder / "store.json").write_text('{"jobs":{},"runs":{}}')
            for _ in range(3):
                shift += 121
                page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
                assert page.scanned == 16 and not page.hard_owners
        key = owners[0]
        home = bucket / key[-1]
        (home / "agents/old-run").mkdir(parents=True)
        assert child(old, _OLD_WRITE, home, home / "conversations", "helper", *key, discovery._pending_owner_id(home)) == "helper"
        context = _context(root)
        context.paths = SimpleNamespace(root=root / "gateway")
        new = loops._OwnerWakeHints(context)
        try:
            checked, original = [], discovery._evaluate_owner_fact_kind

            # 函数用途: 记录第一轮确实重做事实判定的用户。
            def probe(home, deadlines):
                checked.append(home.name)
                return original(home, deadlines)

            with monkeypatch.context() as patch:
                patch.setattr(discovery, "_evaluate_owner_fact_kind", probe)
                # 跨过独立判定缓存的有效期，避免同解释器旧快照替代了磁盘上的接续。
                shift += discovery._FACT_TTL_SECONDS + 121
                page = new.discovery.page(new.home.owners_dir, limit=16, after_cursor=None)
                assert page.scanned == 16 and tuple(owner.owner_id for owner in page.hard_owners) == (key[-1],)
                costs.append(len(checked))
        finally:
            new.close()
        target = root / "back" / "owner_activity.sqlite3"
        assert activity.export_owner_activity_to_legacy(context.paths.root, target) == len(owners)
        with closing(sqlite3.connect(target)) as legacy:
            assert legacy.execute("SELECT count(*) FROM owner_activity").fetchone() == (len(owners),)
            assert not legacy.execute("SELECT name FROM sqlite_schema WHERE name LIKE '%quiet%'").fetchall()
    print("restart-full", costs)
    assert costs == [1, 1]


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
        read = discovery._RetirementRead(float("inf"))
        found = discovery._has_unfinished_task_ledger(home, read=read)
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

# 函数用途: 把已经结束的运行放进正式运行库，保留数据库本来的索引和空闲写前日志行为。
def _history(home, count):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    path = runtime_db_path(home)
    repo = RuntimeRepository(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO agent_runs(agent_run_id,task_run_id,status,created_at,updated_at) "
                       "VALUES(?,?,'DONE',1,2)", ((f"past-{i}", f"task-{i}") for i in range(count)))
    return repo


# 函数用途: 记录一次真实发现读取本户文件的系统调用，另记目录外共享读和完整探测。
def _measure(monkeypatch, home, look):
    import os

    from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

    paths = []
    prefix, original = str(home) + os.sep, os.lstat

    # 函数用途: 保留相对打开的参数和异常行为。
    def read(path, *, dir_fd=None):
        if str(path) == str(home) or str(path).startswith(prefix):
            paths.append(str(path).removeprefix(prefix) if str(path) != str(home) else ".")
        return original(path, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", read)
        result, calls = _file_operations(patch, look)
    return result, paths, calls


# 函数用途: 没有旧任务目录的两类用户也能留下依据。WAL 有新提交时下一次检查必须重读。
def test_unmodified_database_only_owner_does_not_repeat_full_probe(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_activity_index as activity
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.io.sqlite_scope import sqlite_request_scope

    costs = []
    for kind in ("local", "feishu"):
        for count in (200, 2_000):
            root = tmp_path / kind / str(count)
            with _gateway(root, count) as (hints, owners, _), monkeypatch.context() as patch:
                key = ("local", "main", "main") if kind == "local" else owners[0]
                home = hints.home.owner_home_dir if kind == "local" else root / "owners/providers/feishu/users" / key[-1]
                home.mkdir(exist_ok=True, parents=True)
                repo = _history(home, count)
                probe = hints.discovery
                target = discovery.OwnerHomeDiscoveryTarget(discovery._identity(*key), home)
                shift = 0
                clock = SimpleNamespace(time=lambda: time.time() + shift, monotonic=lambda: time.monotonic() + shift,
                                        perf_counter=time.perf_counter, time_ns=lambda: time.time_ns() + int(1e9 * shift))
                patch.setattr(discovery, "time", clock)

                # 函数用途: 在真正的一页上下文内经过登记、核对和签收，仅推进发现时钟。
                def look():
                    nonlocal shift
                    shift += 61
                    with step_looks.one_step(), sqlite_request_scope():
                        looks = discovery._QuietLooks([key] if probe._proven(key) else [], key, activity.next_hint_revision())
                        kind_seen = probe._look(key, target, looks)
                        probe._note_quiet_facts(looks)
                        return kind_seen, key in looks.rows

                with closing(sqlite3.connect(repo.db_path)) as reader:
                    reader.execute("SELECT agent_run_id FROM agent_runs LIMIT 1").fetchone()
                    for _ in range(3):
                        assert look()[0] == "none"
                    result, paths, calls = _measure(patch, home, look)
                    print("runtime-only", kind, count, result, len(paths), dict(calls), sorted(set(paths))[:10])
                    costs.append((result, len(paths), calls["connect"], calls["scandir"]))
                    stamp = repo.db_path.stat().st_mtime_ns
                    repo.upsert_wake(root_task_id="new", next_due_at=time.time() - 1)
                    assert repo.db_path.stat().st_mtime_ns == stamp
                    assert look() == ("hard", False)
    assert all(result == ("none", True) and files <= 3 and connections <= 2 and listed == 0
               for result, files, connections, listed in costs), costs

# 旧版不知道新版的发现依据。每次在独立解释器里运行旧版写入代码，不能通知本机监听器。
_OLD_WRITE = """
import time
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.scheduler import SchedulerJobCreateRequest, SchedulerRepository
home, root = map(Path, sys.argv[1:3])
event, provider, kind, name, owner = sys.argv[3:]
if event in ("message", "wake"):
    store = ConversationStore(root)
    thread = store.threads.get_or_create({
        "channel": "feishu" if provider == "feishu" else "tui", "channel_conversation_id": "from-old",
        "canonical_user_id": name, "channel_user_id": name, "owner_id": owner, "owner_home": str(home),
    }).thread_id
    if event == "message":
        store.messages.append({"thread_id": thread, "role": "user", "content": "from another process"})
    else:
        store.wakes.raise_signal({"thread_id": thread, "root_task_id": "input-1", "reason": "session_message",
                                  "urgency": "normal", "dedupe_key": "old-input", "metadata": {}})
elif event == "job":
    repository = SchedulerRepository(home / "data/scheduler", owner_provider=provider, owner_kind=kind,
                                     owner_id=owner, due_owner_id=name)
    due = time.time() - 1
    repository.create_job(SchedulerJobCreateRequest(
        name="monitor", prompt="look", thread_id="check", source_task_id="",
        schedule={"kind":"every", "every_seconds":600, "anchor_at":due-600, "timezone":"UTC"},
        misfire_grace_seconds=60, skill_refs=[], source_request_id="old-watch", now=due-1))
elif event == "helper":
    target = home / "agents/old-run/state.json"
    write_json_file_atomic(target, {"run_id":"old-run","status":"DONE","runtime_closeout_pending":True})
else:
    raise ValueError(event)
print(json.dumps(event))
"""


# 函数用途: 测试两条实际发现路径的逐户判断。只向旧进程传入隔离目录和合成身份。
@pytest.mark.parametrize("event", ("message", "wake", "job", "helper"))
def test_old_process_changes_seen_on_the_very_next_look(tmp_path, monkeypatch, event):
    import os

    from agent_py_agent.tests._old_release_trees import child, release_1208
    from agent_py_agent.tests.test_quiet_owner_probe import _Rig

    old = release_1208()
    for kind in ("main", "user"):
        costs = []
        for count in (200, 2_000):
            with monkeypatch.context() as patch:
                root = tmp_path / kind / str(count)
                rig = _Rig(root, kind, patch)
                try:
                    _history(rig.home, count)
                    if event == "helper":
                        state = rig.home / "agents/old-run/state.json"
                        state.parent.mkdir(parents=True, exist_ok=True)
                        state.write_text('{"run_id":"old-run","status":"DONE"}')
                    before = time.time() - 600
                    for path in (rig.store.storage.root / "messages").glob("*.jsonl"):
                        os.utime(path, (before, before))
                    past = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(before + 60))
                    rig.curated(last_success_at=past)
                    rig.settle("none")
                    result, paths, calls = _measure(patch, rig.home, rig.look)
                    assert result == ("none", True) and not calls["scandir"]
                    costs.append((len(paths), sum(calls.values())))
                    assert child(old, _OLD_WRITE, rig.home, rig.store.storage.root, event, *rig.key,
                                 rig.agent.home_paths.owner_id) == event
                    expected = "soft" if event == "message" else "hard"
                    assert rig.look() == (expected, False)
                    rig.hints.close()
                    rig.hints = loops._OwnerWakeHints(SimpleNamespace(agent=rig.agent))
                    assert rig.look()[0] == expected
                finally:
                    rig.hints.close()
        print("1208-next", event, kind, costs)
        assert costs[1][0] <= costs[0][0] + 1 and costs[1][1] <= costs[0][1] + 4

# 函数用途: 原样走网关的 16 户分片，计入读目录、优先提示、校验调度与活动索引的开销。
@pytest.mark.parametrize("count", (200, 2_000))
def test_idle_round_at_gateway_scale(tmp_path, monkeypatch, count):
    import os
    from collections import Counter
    from pathlib import Path

    from agent_py_agent.agent import owner_activity_index as activity
    from agent_py_agent.agent.common import cache_freshness, settled_files
    from agent_py_agent.agent.user_space import owner_directory_index
    from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

    with _gateway(tmp_path, count, 1_144) as (hints, owners, _):
        bucket = tmp_path / "owners/providers/feishu/users"
        history = "".join('{"run_id":"past-%d","job_id":"closed","status":"succeeded","finished_at":2}\n'
                          % i for i in range(count))
        for key in owners:
            folder = bucket / key[-1] / "data/scheduler"
            folder.mkdir(parents=True)
            (folder / "history.jsonl").write_text(history)
            (folder / "store.json").write_text('{"jobs":{},"runs":{}}')
        shift = 0
        clock = SimpleNamespace(time=lambda: time.time() + shift, monotonic=lambda: time.monotonic() + shift,
                                perf_counter=time.perf_counter, time_ns=lambda: time.time_ns() + int(1e9 * shift))
        for module in (discovery, activity, cache_freshness, settled_files, owner_directory_index):
            monkeypatch.setattr(module, "time", clock)
        monkeypatch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 60_000)
        probe = hints.discovery

        # 函数用途: 整轮只推进一次时钟，不在各页之间模拟用户写入。
        def lap():
            nonlocal shift
            shift += max(121, probe.next_sweep_at - clock.monotonic())
            cursor, seen = None, 0
            for number in range(1, 2 * len(owners)):
                page = discovery.discover_wake_pending_owner_page(hints.home.owners_dir, limit=16, after_cursor=cursor)
                assert not page.hard_owners and not page.soft_owners
                seen += page.scanned
                cursor = page.next_cursor
                if cursor is None:
                    assert not probe._sweep_failed
                    return number, seen
            raise AssertionError("发现未结束")

        for _ in range(3):
            lap()
        # 半小时后的维护检查仍按原节拍，不能借此重写没有变化的唤醒事实。
        shift += discovery._SETTLED_RECHECK_SECONDS
        paths, stat = Counter(), os.lstat
        with discovery._owner_home_snapshot(hints.home.owners_dir / "providers") as projection:
            changed_rows = projection.connection.total_changes

        # 函数用途: 同一户即使被优先队列和磁盘页先后选中，也按实际读取次数计费。
        def glance(path, *, dir_fd=None):
            if str(path).startswith(str(bucket) + os.sep):
                relative = Path(path).relative_to(bucket)
                paths[relative.parts[0]] += 1
            return stat(path, dir_fd=dir_fd)

        with closing(sqlite3.connect(hints.index.path)) as db:
            before = db.execute("PRAGMA data_version").fetchone()[0]
            with monkeypatch.context() as patch:
                patch.setattr(os, "lstat", glance)
                (pages, seen), calls = _file_operations(patch, lap)
            writes = db.execute("PRAGMA data_version").fetchone()[0] - before
        maximum = max(paths[key[-1]] for key in owners)
        total = sum(calls.values())
        rebuilt = projection.connection.total_changes - changed_rows
        print("gateway-round", count, "pages", pages, "visits", seen, "max", maximum, "calls", total,
              dict(calls), "writes", writes, "sorted", rebuilt)
        assert seen == len(owners) and all(0 < paths[key[-1]] <= 3 for key in owners)
        assert writes == rebuilt == 0 and calls["connect"] <= pages and total <= 6 * len(owners)
        new = bucket / "z-new" / "agents/returning"
        new.mkdir(parents=True)
        (new / "state.json").write_text('{"run_id":"returning","status":"DONE","runtime_closeout_pending":true}')
        shift += max(121, probe.next_sweep_at - clock.monotonic())
        cursor = None
        for _ in range(pages + 1):
            page = discovery.discover_wake_pending_owner_page(hints.home.owners_dir, limit=16, after_cursor=cursor)
            if any(owner.owner_id == "z-new" for owner in page.hard_owners):
                break
            cursor = page.next_cursor
            assert cursor is not None
        else:
            raise AssertionError("目录新增用户没有出现在本轮尾页")
