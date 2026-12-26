"""只用合成用户，按文件调用、建实例数和 SQLite 查询计划核对记忆策展。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.curator_models import MemoryCuratorConfig, MemoryCuratorState
from agent_py_agent.agent.memory_store.curator_state import (
    MemoryCuratorStateStore,
    curator_source_revision,
)
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_curator_dispatch_eligibility import _pending_candidate
from agent_py_agent.tests.test_curator_soft_facts import _Lane, _submit
from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls
from agent_py_agent.tests.test_memory_curator_v2 import _conversation

MAIN = OwnerIdentity.local_main()
IM = OwnerIdentity.provider_user("feishu", "ou_hist")
_WATCH = []


# 函数用途: 与 test_fc_owner_idle_calls 同口径，另记相对目录描述符打开、改名、建目录和删除。
def _audit(event, args):
    if _WATCH and event in {"open", "os.scandir", "os.listdir", "os.stat", "sqlite3.connect",
                            "os.mkdir", "os.rename", "os.remove"}:
        counts, connections = _WATCH[-1]
        counts[event] += 1
        if event == "sqlite3.connect":
            connections.append(str(args[0]))


sys.addaudithook(_audit)


# 函数用途: 只计调度和预检，不把造库与外进程写入算在查账一方。
@contextmanager
def _meter():
    counts, connections = Counter(), []
    _WATCH.append((counts, connections))
    try:
        yield counts
    finally:
        _WATCH.pop()
    counts["writable"] = sum("mode=ro" not in uri for uri in connections)


# 函数用途: 模拟另一进程写旧格式审计分片，文件名与目录时间不变。
def _append_audit(path):
    subprocess.run([sys.executable, "-I", "-c",
                    'import sys; print(sys.argv[2], file=open(sys.argv[1], "a"))',
                    str(path), '{"event_id":"new","event":"tool"}'], check=True, timeout=30)


# 函数用途: 真实运行库里放两档已完成线程，保持未分析的原始索引选择。
def _database(home, count):
    path = runtime_db_path(home)
    repository = RuntimeRepository(path)
    with repository.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        for statement in kept_files._SCHEMA_SQL:
            db.execute(statement)
        db.execute("INSERT OR REPLACE INTO kept_families(family,enabled,changes) VALUES ('user_conv_thread',1,?)",
                   (count,))
        db.executemany("INSERT INTO kept_files(family,key,body,mtime_ns,revision) "
                       "VALUES('user_conv_thread',?,?,1,?)",
                       ((f"t-{i}.json", json.dumps({"thread_id": f"t-{i}"}).encode(), i + 1)
                        for i in range(count)))
        db.executemany("INSERT INTO metadata(key,value) VALUES(?, 'done')",
                       ((f"history.{i}",) for i in range(count)))
    return path


# 函数用途: 对实际只读探针执行过的查询逐句检查，禁止退化成扫大表。
def _plans(path):
    from agent_py_agent.agent.memory_store.curator_dispatch import runtime_work

    sql = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.set_trace_callback(sql.append)
        assert runtime_work(db) == (0, False)
        db.set_trace_callback(None)
        plans = [db.execute("EXPLAIN QUERY PLAN " + query).fetchone()[3] for query in sql]
    assert len(plans) == 2 and all("SEARCH metadata" in plan for plan in plans)
    return plans


# 函数用途: 验证只看实际来源，清理的写入及 WAL 回收不生成新票，旧写者仍能唤醒。
@pytest.mark.parametrize("owner", [MAIN, IM])
def test_input_revision_ignores_housekeeping_and_detects_rows(tmp_path, owner):
    writable = []
    costs = []
    changes = []
    for count in (5_000, 50_000):
        home = resolve_owner_home(tmp_path / str(count), owner).home_dir
        audit = home / "audit/2026-12-24.jsonl"
        audit.parent.mkdir(parents=True)
        audit.write_text("".join('{"event_id":"e-%d","event":"tool"}\n' % i for i in range(count)))
        path = _database(home, count)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            before = curator_source_revision(home)
            assert before
            (home / "data").mkdir(exist_ok=True)
            (home / "data/maintenance.json").write_text('{"maintenance_epoch":2}')
            writer.execute("INSERT INTO metadata(key,value) VALUES('unrelated','1')")
            writer.commit()
            assert curator_source_revision(home) == before
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with _count_owner_fs_calls(home) as local, _meter() as calls:
            assert curator_source_revision(home) == before
        print("用户目录来源调用", owner.provider, count, len(local))
        assert len(local) <= 15
        costs.append(calls.total() - calls["writable"])
        writable.append(calls["writable"])
        _append_audit(audit)
        second = curator_source_revision(home)
        candidate = home / "memory/candidates.jsonl"
        candidate.parent.mkdir(exist_ok=True)
        candidates = CandidateService(candidate)
        _pending_candidate(NS(candidate_service=candidates), "pending_review")
        third = curator_source_revision(home)
        assert third
        candidates.compact_terminal_candidates()
        cleaned = curator_source_revision(home)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("UPDATE kept_families SET changes=changes+1 WHERE family='user_conv_thread'")
            writer.commit()
        fourth = curator_source_revision(home)
        changes.append((second != before, third != second, cleaned == third, fourth != cleaned))
    print("来源", owner.provider, costs, changes, "可写连接", writable)
    assert not any(writable)
    assert costs[1] <= costs[0] + 2
    assert all(all(row) for row in changes)
    print("五万行查询计划", _plans(path))


# 函数用途: 在同一本地日期里跑完所有到期页，时钟由调用者推进，避免机器繁忙影响计数。
def _drain(supervisor):
    for page in range(1145):
        supervisor._next_curator_run_at = 0
        supervisor._run_due_curators()
        if not supervisor._registry.curator_page(loops.time.monotonic(), 1):
            return page + 1
    pytest.fail("策展到期页未走完")


# 函数用途: 真实登记表、预热和票号确认，只把昂贵的构造器换成可计数的入口。
def _supervisor(root, owners, built, base_runs):
    cfg = NS(memory_curator_enabled=True, enable_self_learning=True, memory_curator_workers=2,
             owner_maintenance_scan_interval_seconds=60, memory_curator_interval_seconds=10800,
             timezone="UTC", curator_daily_quota=0)
    settings = MemoryCuratorConfig()

    # 函数用途: 留下建实例的身份；不替被测代码写入任何运行结果。
    def build(owner, *, hard):
        assert not hard
        built.append(owner.owner_id)

    base = resolve_owner_home(root, MAIN)
    service = NS(config=settings, _effective_config=lambda: settings, timezone_name="UTC",
                 state_store=MemoryCuratorStateStore(base.curator_state_json))
    s = object.__new__(loops._BackgroundMainSupervisor)
    s._base_agent = NS(config=cfg, memory_curator=service, home_paths=NS(root=root, owner_home_dir=base.home_dir))
    s._registry = ActiveOwnerRegistry(max_owners=len(owners) + 1)
    s._owner_pool, s._managed_owner_pool = NS(peek=lambda owner: None, get=build), NS()
    s._curator_inflight, s._curator_owner_inflight, s._curator_active_owners = {}, {}, {}
    s._curator_async_enabled = True
    s._get_curator_executor = s._get_owner_warmup_executor = lambda: NS(submit=_submit)
    s._safe_run_curator = lambda target, label: base_runs.append(label)
    s._owner_step_runner = NS(run=lambda key, work: work())
    for owner in owners:
        assert s._registry.record_discovered_soft(owner, "initial")
    return s


# 函数用途: 旧消息按原页走完才留一份证明，重建服务只复核来源。旧版原子更新线程后不能沿用它。
def test_completed_thread_round_survives_restart(tmp_path, monkeypatch):
    import time

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.memory_store.curator import _PrecollectedBatch
    from agent_py_agent.tests.test_memory_curator_v2 import _service, _StaticStructuredBackend

    clock = datetime(2026, 12, 25, 23, 10, tzinfo=timezone.utc)
    costs = []
    for count in (200, 2000):
        home = tmp_path / str(count)
        store, thread, message = _conversation(home, message_at=clock.timestamp() - 86400)
        cursors = {thread.thread_id: message.message_id}
        for i in range(1, count):
            tid, mid = f"th-{i}", f"msg-{i}"
            record = {**thread.to_dict(), "thread_id": tid, "channel_conversation_id": f"chat-{i}"}
            store.storage.thread_path(tid).write_text(json.dumps(record))
            row = {**message.to_dict(), "thread_id": tid, "message_id": mid}
            store.storage.message_path(tid).write_text(json.dumps(row) + "\n")
            cursors[tid] = mid
        service = _service(home, _StaticStructuredBackend({}), store, timezone_name="UTC")
        initial = MemoryCuratorState(per_thread_cursors=cursors, processed_count=count,
                                     last_success_at=(clock - timedelta(hours=2)).isoformat())
        service.state_store.path.write_text(json.dumps(initial.to_dict()))
        # 只推进缓存可信窗口所见的墙钟，文件时间和目录身份均由文件系统提供。
        monkeypatch.setattr(cache_freshness, "time", NS(time=lambda: time.time() + 60))
        for page in range(count):
            batch = service._collect(initial, include_formal=False)
            assert not batch.messages and not batch.load_errors and not batch.isolated_message_errors
            if not batch.message_scan_partial:
                break
            assert not batch.checked_threads
        assert page > 0 and batch.checked_threads
        prepared = _PrecollectedBatch(batch, initial, service.config.revision(), frozenset(), 0)
        result = service.run(reason="daily_finalize", now=clock, precollected_batch=prepared)
        assert result.status == "succeeded"
        state = MemoryCuratorStateStore(service.state_store.path).load()
        assert state.checked_threads and state.processed_count == count
        with _meter() as calls:
            deadline = MemoryCuratorStateStore.settle_idle(
                home, config=service.config, timezone_name="UTC", now=clock.timestamp(),
                commit=lambda operation: operation())
        assert deadline is not None, (state, calls)
        costs.append(calls.total())
        subprocess.run([sys.executable, "-I", "-c",
                        'import sys,pathlib; p=pathlib.Path(sys.argv[1]); q=p.with_suffix(".tmp"); '
                        'q.write_bytes(p.read_bytes()); q.replace(p)', str(store.storage.thread_path(thread.thread_id))],
                       check=True, timeout=30)
        assert MemoryCuratorStateStore.settle_idle(
            home, config=service.config, timezone_name="UTC", now=clock.timestamp(),
            commit=lambda operation: operation()) is None
        print("完整线程轮次", count, "页数", page + 1, "重启", costs[-1])
    assert costs[1] <= costs[0] + 2


# 函数用途: 复刻旧版已消费的原始审计分片和日期，不预置新程序特有的提示。
def _finished(home, clock, rows, count, *, daily):
    path = home / "audit/2026-12-24.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(rows)
    os.utime(path, (clock.timestamp() - 86400, clock.timestamp() - 86400))
    state = MemoryCuratorState(
        last_processed_audit_event_id=f"e-{count - 1}", processed_count=count,
        last_run_at=(clock - timedelta(hours=9)).isoformat(),
        last_success_at=(clock - timedelta(hours=8)).isoformat(),
        last_daily_finalize_date=(clock.date() - timedelta(days=int(daily))).isoformat(),
    )
    saved = home / "memory/curator/state.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps(state.to_dict()))
    return path


# 函数用途: 三个确有工作的用户交给原策展器消费，工作量不记到空闲调度。测试不代写任何成功回执。
def _run_open_work(home, clock, count):
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.memory_store.curator_models import CURATOR_OUTPUT_SCHEMA_VERSION
    from agent_py_agent.tests.test_memory_curator_v2 import _service, _StaticStructuredBackend

    backend = _StaticStructuredBackend({
        "schema_version": CURATOR_OUTPUT_SCHEMA_VERSION, "daily_events": [], "candidates": [],
        "processed_message_refs": [], "processed_audit_refs": [{"event_id": "new"}],
        "unresolved_refs": [], "warnings": [],
        "next_cursor": {"per_thread_cursors": [], "last_audit_event_id": "new"},
    })
    service = _service(home, backend, ConversationStore(home / "conversations"), timezone_name="UTC")
    requested = bool(service.state_store.load().pending_reasons)
    result = service.run_if_due(now=clock)
    assert result.status == "succeeded", result
    if service.state_store.load().pending_reasons:
        assert service.run_if_due(now=clock).status == "succeeded"
    state = service.state_store.load()
    assert not state.pending_reasons and state.processed_count == count + int(not requested)
    assert requested or state.last_processed_audit_event_id == "new"


# 函数用途: 旧版存量上重启，两个冷用户改动审计、一个显式请求。静默复核后由另一进程追加一条。
def test_restart_and_1144_people(tmp_path, monkeypatch):
    clock = datetime(2026, 12, 25, 23, 10, tzinfo=timezone.utc)
    tick = NS(now=1000)
    timer = NS(monotonic=lambda: tick.now, time=lambda: clock.timestamp() + tick.now - 1000)
    monkeypatch.setattr(loops, "time", timer)
    monkeypatch.setattr(wake, "time", timer)
    owners = [OwnerIdentity.provider_user("feishu", f"ou_{i:04}") for i in range(1143)]
    expected = [owners[i].owner_id for i in (7, 582, 1142)]
    results = []
    for count in (200, 2000):
        root, tick.now = tmp_path / str(count), 1000
        rows = b"".join(b'{"event_id":"e-%d","event":"tool"}\n' % i for i in range(count))
        files = [_finished(resolve_owner_home(root, owner).home_dir, clock, rows, count, daily=i % 2 == 0)
                 for i, owner in enumerate([*owners, MAIN])]
        for i in (7, 582):
            _append_audit(files[i])
        MemoryCuratorStateStore(resolve_owner_home(root, owners[-1]).curator_state_json).request("task_complete")
        built, base_runs = [], []
        supervisor = _supervisor(root, owners, built, base_runs)
        with _meter() as calls:
            _drain(supervisor)
        assert calls["writable"] == 0
        first = sorted(built)
        assert set(expected) <= set(first)
        for i in (7, 582, 1142):
            _run_open_work(resolve_owner_home(root, owners[i]).home_dir, clock, count)
        tick.now += 301
        built.clear()
        with _meter() as quiet:
            _drain(supervisor)
        revisited = set(built)
        with _meter() as still:
            tick.now += 301
            _drain(supervisor)
        revisited.update(built)
        assert still["writable"] == 0
        _append_audit(files[910])
        owner = owners[910]
        home = resolve_owner_home(root, owner).home_dir
        assert supervisor._registry.record_discovered_soft(owner, wake._soft_revision(home))
        built.clear()
        _drain(supervisor)
        print("重启", count, "建实例", len(first), "调用", calls.total(), "再访", len(revisited),
              "再访调用", quiet.total(), "静默", still.total(), "变化", built, "主用户", len(base_runs))
        results.append((first, calls.total(), revisited, list(built), len(base_runs)))
    for first, cost, revisited, changed, base_count in results:
        assert first == expected
        assert not revisited
        assert changed == [owners[910].owner_id]
        assert base_count == 0
        assert cost <= 572 * 60 + 572 * 15
    assert results[1][1] <= results[0][1] + 3


# 函数用途: 有运行库、会话和审计的老用户各验一次，按原有用户目录口径另列进程全部事件。
@pytest.mark.parametrize("owner", [MAIN, IM])
def test_resident_and_cold_daily_budget(tmp_path, owner, monkeypatch):
    clock = datetime(2026, 12, 25, 23, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(loops, "time", NS(time=clock.timestamp, monotonic=lambda: 1000))
    measurements = []
    for count in (5000, 50000):
        root = tmp_path / str(count)
        location = resolve_owner_home(root, owner)
        home = location.home_dir
        rows = b"".join(b'{"event_id":"e-%d","event":"tool"}\n' % i for i in range(count))
        audit = _finished(home, clock, rows, count, daily=True)
        _database(home, count)
        store, thread, message = _conversation(home, message_at=clock.timestamp() - 86400)
        raw = json.loads(location.curator_state_json.read_text())
        raw["per_thread_cursors"] = {thread.thread_id: message.message_id}
        location.curator_state_json.write_text(json.dumps(raw))
        built, runs = [], []
        costs = []
        for limit in (60, 15):
            supervisor = _supervisor(root, [IM] if owner == IM else [], built, runs)
            if owner == IM:
                supervisor._curator_base_due = 2000
            with _meter() as all_calls, _count_owner_fs_calls(home) as calls:
                _drain(supervisor)
            print("单人", owner.provider, count, limit, len(calls), all_calls)
            costs.append(len(calls))
            assert not built and not runs
            assert len(calls) <= limit
            assert not all_calls["writable"]
            current = json.loads(location.curator_state_json.read_text())
            assert current["last_daily_finalize_date"] == "2026-12-25"
            assert current["last_success_at"] == raw["last_success_at"]
            assert current["per_thread_cursors"] == raw["per_thread_cursors"]
        measurements.append(costs)
        before = wake._soft_revision(home)
        store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "新消息"})
        assert wake._soft_revision(home) != before
        audit.write_bytes(b"damaged\n" + rows)
        _append_audit(audit)
        supervisor = _supervisor(root, [IM] if owner == IM else [], built, runs)
        if owner == IM:
            supervisor._curator_base_due = 2000
        _drain(supervisor)
        assert len(built if owner == IM else runs) == 1
    assert all(b <= a + 2 for a, b in zip(*measurements, strict=True))


# 函数用途: 原预热线程核对后新请求抢先落盘，不能越过它签旧日终，也不能写穿链接。
def test_idle_state_race_and_link(tmp_path, monkeypatch):
    clock = datetime(2026, 12, 25, 23, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(loops, "time", NS(time=clock.timestamp, monotonic=lambda: 1000))
    costs = []
    for count in (200, 2000):
        root = tmp_path / str(count)
        location = resolve_owner_home(root, IM)
        rows = b"".join(b'{"event_id":"e-%d","event":"tool"}\n' % i for i in range(count))
        _finished(location.home_dir, clock, rows, count, daily=True)
        state = MemoryCuratorStateStore(location.curator_state_json)

        # 函数用途: 与实际请求同一把锁，确定性交错在短提交前。
        def changed(operation):
            state.request("task_complete")
            return operation()

        with _meter() as calls:
            assert MemoryCuratorStateStore.settle_idle(
                location.home_dir, config=MemoryCuratorConfig(), timezone_name="UTC",
                now=clock.timestamp(), commit=changed) is None
        assert state.load().pending_reasons == ["task_complete"]
        assert state.load().last_daily_finalize_date == "2026-12-24"
        costs.append(calls.total())
        other = resolve_owner_home(root, MAIN)
        _finished(other.home_dir, clock, rows, count, daily=True)
        state.path.unlink()
        state.path.symlink_to(other.curator_state_json)
        assert MemoryCuratorStateStore.settle_idle(
            location.home_dir, config=MemoryCuratorConfig(), timezone_name="UTC",
            now=clock.timestamp(), commit=lambda operation: operation()) is None
        assert json.loads(other.curator_state_json.read_text())["last_daily_finalize_date"] == "2026-12-24"
    assert costs[1] <= costs[0] + 2


# 函数用途: 有旧日记的人没有新输入时直接签日终，不建代理。没核完、投影被删过、日记就地改过、
#   多出一天或没有检索库时，都交回原维护。
@pytest.mark.parametrize("owner", [MAIN, IM])
def test_settled_diary_needs_no_agent(tmp_path, owner, monkeypatch):
    import time

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.memory_store.curator_dispatch import idle_window
    from agent_py_agent.agent.memory_store.daily_index import DailyEventIndex
    from agent_py_agent.tests.support.slice_clock import module_clock
    from agent_py_agent.tests.test_hist_tidy import _daily_history

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    clock = datetime(2026, 12, 25, 23, 10, tzinfo=timezone.utc)
    config, costs = MemoryCuratorConfig(), []
    for count in (200, 2000):
        location = resolve_owner_home(tmp_path / str(count), owner)
        home = location.home_dir
        rows = b"".join(b'{"event_id":"e-%d","event":"tool"}\n' % i for i in range(count))
        _finished(home, clock, rows, count, daily=True)
        store, daily, _ = _daily_history(home, count)

        # 函数用途: 此刻能不能不建代理就签日终。
        def quiet(home=home):
            return idle_window(home, config, "UTC", clock.timestamp()) is not None

        # 函数用途: 走到这一轮核对的末页。
        def verify(store=store, daily=daily):
            for _ in range(40):
                report = DailyEventIndex(store, daily).maintain(max_rows=4096)
                if report["prune_complete"] and report["backfill_complete"]:
                    return
            pytest.fail("日记核对没有走完")

        # 函数用途: 旧版只删投影、不动日记目录，下一轮因此从头核对。
        def forget(store=store):
            assert store.delete_record(store.record_page("daily_event", limit=1)[0]["id"])

        assert not quiet()
        DailyEventIndex(store, daily).maintain(max_rows=1, max_shards=1)
        assert not quiet()
        # 坏的一天修好后续完这一轮，它比这一轮的开始新，还不能算核对过。
        (daily / "2026-12-07.jsonl").write_text("", encoding="utf-8")
        verify()
        assert not quiet()
        shard = daily / "2026-12-08.jsonl"
        for change in ("projection", "edited", "day"):
            if change == "projection":
                forget()
            elif change == "edited":
                before = shard.stat()
                shard.write_bytes(shard.read_bytes())
                os.utime(shard, ns=(before.st_atime_ns, before.st_mtime_ns))
            else:
                (daily / "2026-12-20.jsonl").write_text("", encoding="utf-8")
            assert not quiet(), change
            if change != "projection":
                forget()
            verify()
            assert quiet(), change
        with _meter() as calls:
            assert MemoryCuratorStateStore.settle_idle(
                home, config=config, timezone_name="UTC", now=clock.timestamp(),
                commit=lambda operation: operation()) is not None
        assert not calls["writable"]
        costs.append(calls.total())
        assert json.loads(location.curator_state_json.read_text())["last_daily_finalize_date"] == "2026-12-25"
        store.db_path.rename(store.db_path.with_name("gone.db"))
        assert not quiet()
    print("旧日记签日终", owner.provider, costs)
    assert costs[1] <= costs[0] + 2


# 函数用途: 真实登记、消费、游标和额度路径在两档历史后都能提交，重启不能再消费同一条消息。
def test_new_item_consumed_once(tmp_path, monkeypatch):
    measures = []
    for count in (200, 2000):
        lane = _Lane(tmp_path / str(count), monkeypatch, model="synthetic")
        for data in lane.owners.values():
            audit = data.home / "audit/2026-01-01.jsonl"
            audit.parent.mkdir(exist_ok=True)
            audit.write_bytes(b"".join(b'{"event_id":"e-%d","event":"tool"}\n' % i for i in range(count)))
            payload = json.loads(data.state.path.read_text())
            payload.update(processed_count=count, last_processed_audit_event_id=f"e-{count-1}",
                           last_daily_finalize_date="2026-01-01",
                           last_success_at=(lane.now() - timedelta(hours=2)).isoformat())
            data.state.path.write_text(json.dumps(payload))
        lane.tick(0)
        for data in lane.owners.values():
            current = data.state.load()
            assert not current.pending_reasons and current.processed_count == count + 1
            assert current.per_thread_cursors[data.thread.thread_id] == data.store.messages.after_report(
                data.thread.thread_id, after_message_id="", limit=1)[0][0].message_id
        lane.supervisor._registry = ActiveOwnerRegistry(max_owners=2)
        with _meter() as calls:
            lane.tick(60)
        measures.append(calls.total())
        for data in lane.owners.values():
            assert data.state.load().processed_count == count + 1
    print("真实消费后重查", measures)
    assert measures[1] <= measures[0] + 4
