"""无目录通知的网关复查，跨进程调度和单户损坏隔离。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness, settled_files
from agent_py_agent.agent.user_space import owner_directory_index
from agent_py_agent.tests.test_hist_people import _gateway
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False


# 函数用途: 让同一页内的墙钟和单调时钟一致，按原间隔推进，不依赖宿主负载和目录订阅。
def _clock(patch):
    clock = SimpleNamespace(now=time.time(), tick=time.monotonic(), perf_counter=time.perf_counter)
    clock.time = lambda: clock.now
    clock.time_ns = lambda: int(clock.now * 1e9)
    clock.monotonic = lambda: clock.tick
    for module in (discovery, activity, cache_freshness, settled_files, owner_directory_index):
        patch.setattr(module, "time", clock)
    patch.setattr(discovery.QuietOwnerRevisions, "create", lambda owners: None)
    return clock


# 函数用途: 走完本次通知或定时扫描的所有续页，统计真正检查的用户数。
def _round(hints, clock, seconds, *, wake):
    clock.now += seconds
    clock.tick += seconds
    cursor, visits = None, 0
    for page_number in range(1, 512):
        page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=cursor,
                                    priority_wake=wake and page_number == 1)
        visits += page.scanned
        cursor = page.next_cursor
        if cursor is None:
            return visits
    raise AssertionError("优先续页未结束")


# 函数用途: 没有目录订阅时也只在常规轮次复核全部安静户，中间来的提前通知不重启全量扫描。
@pytest.mark.parametrize("count", (200, 2_000))
def test_early_wake_between_two_regular_rounds(tmp_path, monkeypatch, count):
    with _gateway(tmp_path, count, 1_144) as (hints, owners, _):
        history = "".join('{"run_id":"r%d","job_id":"closed","status":"succeeded","finished_at":1}\n' % i
                          for i in range(count))
        for key in owners:
            folder = tmp_path / "owners/providers/feishu/users" / key[-1] / "data/scheduler"
            folder.mkdir(parents=True)
            (folder / "history.jsonl").write_text(history)
            (folder / "store.json").write_text('{"jobs":{},"runs":{}}')
        clock = _clock(monkeypatch)
        probe = hints.discovery
        probe.activate_revisions(hints._source_current)
        assert probe.revisions is None
        for _ in range(2):
            _round(hints, clock, max(0, probe.next_sweep_at - clock.tick) + 1, wake=False)
        assert len(probe._settled) == len(owners) and not probe._sweep_failed
        first = _round(hints, clock, probe.next_sweep_at - clock.tick, wake=False)
        planned = probe.next_sweep_at
        rest = len(owners) * discovery._SWEEP_REST_PER_QUIET_OWNER_SECONDS
        assert planned - clock.tick == pytest.approx(rest) and rest > hints.rescan
        key = owners[-1]
        hints.index.note_deadline(key, "runtime_wake", clock.now - 1, revision=activity.next_hint_revision())
        early, calls = _file_operations(monkeypatch, lambda: _round(hints, clock, 1, wake=True))
        assert probe.next_sweep_at == planned
        hints.index.note_deadline(key, "runtime_wake", None, revision=activity.next_hint_revision())
        hints.index.note_activity(owners[1], clock.now)
        hints.index.note_facts(owners[2], None, None, revision=activity.next_hint_revision())
        changed = _round(hints, clock, 1, wake=True)
        second = _round(hints, clock, planned - clock.tick, wake=False)
        print("no-subscription", count, first, early, changed, second, "early-calls", sum(calls.values()))
        assert (first, early, changed, second) == (1_144, 1, 1, 1_144)
        assert sum(calls.values()) < 256


# 函数用途: 上一页收割得晚或中间收到通知，都不把下一次定时复核推到一个新间隔以后。
def test_wake_keeps_regular_review_deadline(tmp_path, monkeypatch):
    from concurrent.futures import Future

    from agent_py_agent.cli import gateway_loops as loops

    clock = _clock(monkeypatch)
    monkeypatch.setattr(loops, "time", clock)
    checks = []
    for count in (200, 2_000):
        with _gateway(tmp_path / str(count), count) as (hints, owners, _):
            assert _round(hints, clock, 121, wake=False) == len(owners)
            deadline = clock.tick + hints.backstop
            supervisor = object.__new__(loops._BackgroundMainSupervisor)
            supervisor._registry = hints.base._active_owner_registry
            supervisor._next_wake_rescan_at = deadline
            hints.bind_controller("runtime_wake", supervisor)
            clock.tick += 30
            clock.now += 30
            future = Future()
            future.set_result(hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None, priority_wake=True))
            supervisor._apply_owner_discovery(future, None, hints.backstop)
            checks.append(supervisor._next_wake_rescan_at - deadline)
            # 到点仍来看一次；安静的户没有新动静，留给下一次扫盘。
            assert _round(hints, clock, deadline - clock.tick, wake=False) == 0
            assert _round(hints, clock, hints.discovery.next_sweep_at - clock.tick, wake=False) == len(owners)
    print("regular-drift", checks)
    assert checks == [0, 0]


# 函数用途: 两个持有者交错发表同一行，较新的同值观察不写库，较旧的单行及整页也不能倒写。
@pytest.mark.parametrize("database", ("gateway_state.sqlite3", "owner_activity.sqlite3"))
def test_same_value_prevents_late_observations(tmp_path, monkeypatch, database):
    costs = []
    for count in (5_000, 50_000):
        index = activity.OwnerActivityIndex(tmp_path / str(count) / database)
        other = activity.OwnerActivityIndex(index.path)
        local, user = ("local", "main", "main"), ("feishu", "user", "changed")
        rows = [(local, False, False), (user, False, True)]
        index.note_facts_page([(("feishu", "user", f"past-{i}"), False, False) for i in range(count)] + rows, revision=10)
        before = [index.row(key)["facts_checked_at"] for key in (local, user)]
        with closing(sqlite3.connect(index.path)) as reader:
            seen = reader.execute("PRAGMA data_version").fetchone()
            _, calls = _file_operations(monkeypatch, lambda: index.note_facts_page(rows, revision=12))
            assert reader.execute("PRAGMA data_version").fetchone() == seen
            costs.append(sum(calls.values()))
            other.note_facts(local, True, False, revision=11)
            other.note_facts_page([(user, None, None), (local, False, True)], revision=11)
            assert reader.execute("PRAGMA data_version").fetchone() == seen
        assert [(index.row(key)["hard_facts"], index.row(key)["soft_facts"]) for key in (local, user)] == [(0, 0), (0, 1)]
        assert [index.row(key)["facts_checked_at"] for key in (local, user)] == before
        other.note_facts_page([(local, True, False), (user, False, False)], revision=13)
        assert index.row(local)["hard_facts"] == 1 and not index.row(user)["soft_facts"]
        # 另一户的先到观察仍可发表，不能把一户的下界当成全库的。
        index.note_facts(("feishu", "user", "past-0"), True, False, revision=11)
        assert other.row(("feishu", "user", "past-0"))["hard_facts"] == 1
    print("same-observation", database, costs)
    assert costs[1] <= costs[0] + 4


# 函数用途: 旧写者已获准但还没开始事务时，后来的省写必须留下可持久比较的修订，不能刷新正文检查时间。
def test_inflight_fact_writer_cannot_undo_later_page(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    results = []
    for count in (200, 2_000):
        index = activity.OwnerActivityIndex(tmp_path / str(count) / "gateway_state.sqlite3")
        other = activity.OwnerActivityIndex(index.path)
        owner = ("feishu", "user", "target")
        index.note_facts_page([(("feishu", "user", f"past-{i}"), False, False) for i in range(count)], revision=9)
        index.note_facts(owner, False, False, revision=10, digest="settled")
        before = index.row(owner)["facts_checked_at"]
        write = other._write

        # 函数用途: 在进入旧事务之前按确定次序提交同值的新观察，不用线程时序碰运气。
        @contextmanager
        def interrupted():
            clock.now += 1
            index.note_facts_page([(owner, False, False)], revision=12)
            with write() as conn:
                yield conn

        monkeypatch.setattr(other, "_write", interrupted)
        other.note_facts(owner, True, False, revision=11)
        row = index.row(owner)
        results.append((row["hard_facts"], row["facts_checked_at"] - before, index.quiet_digests([owner])))
    print("inflight-order", results)
    assert results == [(0, 0, {owner: "settled"})] * 2


# 函数用途: 先让真实网关发现器把摘要签进活动库，再按同一路径重建两份索引的持有者。
@contextmanager
def _restarted(root, count, clock):
    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.tests.test_gateway_cold_wake_slices import _context

    with _gateway(root, count, 32) as (first, owners, _):
        for key in owners:
            folder = root / "owners/providers/feishu/users" / key[-1] / "data/scheduler"
            folder.mkdir(parents=True)
            (folder / "store.json").write_text('{"jobs":{},"runs":{}}')
        for _ in range(3):
            assert _round(first, clock, first.rescan + 1, wake=False) == len(owners)
        assert len(first.index.quiet_digests(owners)) == len(owners)
    context = _context(root)
    context.paths = SimpleNamespace(root=root / "gateway")
    hints = loops._OwnerWakeHints(context)
    try:
        yield hints, owners
    finally:
        hints.close()


# 函数用途: 一户的维护检查读不到时，只重查这一户，排在磁盘页之外的紧急唤醒仍要在本页返回。
@pytest.mark.parametrize("fault", (OSError, sqlite3.OperationalError))
def test_cold_maintenance_error_does_not_discard_the_priority_page(tmp_path, monkeypatch, fault):
    clock = _clock(monkeypatch)
    costs = []
    for count in (200, 2_000):
        root = tmp_path / str(count)
        with _restarted(root, count, clock) as (hints, owners):
            broken, due = owners[0], owners[-1]
            pending = root / "owners/providers/feishu/users" / due[-1] / "conversations/wake_queue/urgent"
            pending.mkdir(parents=True)
            (pending / "work.json").write_text('{"status":"pending","root_task_id":"pending"}')
            hints.index.note_deadline(due, "scheduler_due", clock.now - 1, revision=activity.next_hint_revision())
            real = hints.discovery.renew_maintenance
            renewals = []

            # 函数用途: 一个用户的维护读出错，普通登记仍走生产实现。
            def renew(key, home):
                renewals.append(key)
                if key == broken:
                    raise fault("cold maintenance unreadable")
                return real(key, home)

            hints.discovery.renew_maintenance = renew

            # 函数用途: 走最外层投影异常处理，不能用内部调用漏掉降级时被放弃的用户。
            def first_page():
                return discovery.discover_wake_pending_owner_page(hints.home.owners_dir, limit=16)

            page, calls = _file_operations(monkeypatch, first_page)
            costs.append(sum(calls.values()))
            assert broken in renewals
            assert [activity.owner_key(owner) for owner in page.hard_owners] == [due]
            assert hints.discovery._sweep_failed
            assert page.scanned == 17 and set(hints._runtime_discovered) == {broken, due}
            assert len(renewals) == 16
    print("cold-maintenance", fault.__name__, costs)
    assert costs[1] <= costs[0] + 12


# 函数用途: 冷摘要与持久期限是两种提示。原运行库已经没有待办时，重启的第一轮只给残留行安排一次对账。
def test_expired_runtime_deadline_is_cleared_once_after_restart(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_idle_discovery_revisions import _drain

    clock = _clock(monkeypatch)
    costs = []
    for count in (200, 2_000):
        with _restarted(tmp_path / str(count), count, clock) as (hints, owners):
            key = owners[0]
            index = hints.index
            assert key in index.quiet_digests([key])
            index.note_deadline(key, "runtime_wake", clock.now - 10, revision=activity.next_hint_revision())
            assert index.due_owners("runtime_wake", now=clock.now, limit=16) == [key]
            first = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
            assert first.scanned == 16 and first.next_cursor
            assert list(hints._runtime_discovered) == [key]
            _, calls = _file_operations(monkeypatch, lambda: _drain(hints))
            costs.append(sum(calls.values()))
            assert index.row(key)["next_wake_at"] is None
            assert index.due_owners("runtime_wake", now=clock.now, limit=16) == []
            last = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=first.next_cursor)
            assert last.scanned == 16 and last.next_cursor is None
            with closing(sqlite3.connect(index.path)) as reader:
                version = reader.execute("PRAGMA data_version").fetchone()
                assert _round(hints, clock, 1, wake=True) == 0
                assert not hints._runtime_discovered
                assert reader.execute("PRAGMA data_version").fetchone() == version
    print("expired-runtime", costs)
    assert costs[1] <= costs[0] + 4


# 函数用途: 一户先遇到坏关联，下一工作区仍能中途保存游标、重启续读、记住终态，再往后的活任务照样可见。
@pytest.mark.parametrize("damage", ('{"task_id":"wrong","status":"completed"}', "{"), ids=("identity", "json"))
def test_bad_workspace_does_not_poison_later_link_receipts(tmp_path, monkeypatch, damage):
    from collections import OrderedDict

    from agent_py_agent.tests.test_hist_people import _links

    clock = _clock(monkeypatch)
    costs = []
    for bucket in ("local/main", "providers/feishu/users/person"):
        for count in (200, 2_000):
            home = tmp_path / str(count) / "owners" / bucket
            healthy = _links(home, count)
            workspaces = home.joinpath(*discovery._TASK_DISCOVERY_WORKSPACE)
            damaged = workspaces / "a-damaged/conversations/tasks"
            damaged.mkdir(parents=True)
            (damaged / "broken.json").write_text(damage)
            clock.now += 121
            size = discovery.STORAGE_LANE_SLICE_ENTRIES

            # 函数用途: 使用和真实调度相同的条目预算，第一片恰好走到健康目录的第一张签收位置。
            def visit(entries):
                read = discovery._RetirementRead(float("inf"), entries=entries)
                return discovery._has_unfinished_task_ledger(home, read=read)

            assert visit(size + 4) is None
            saved = discovery._closed_links(home, healthy, healthy.lstat())
            assert saved and saved.cursor and not saved.complete
            monkeypatch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            for _ in range(count // size + 2):
                visit(size)
                if discovery._closed_links(home, healthy, healthy.lstat()).complete:
                    break
            else:
                pytest.fail("健康工作区没有接续到末页")
            assert not discovery._closed_links(home, damaged, damaged.lstat()).complete
            monkeypatch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            result, calls = _file_operations(monkeypatch, lambda: visit(size))
            assert result is not True
            costs.append(sum(calls.values()))
            state = home / "tasks/2026-12-25/live/work/state.json"
            state.parent.mkdir(parents=True)
            state.write_text('{"task_id":"live","status":"RUNNING"}')
            later = workspaces / "z-later/conversations/tasks"
            later.mkdir(parents=True)
            (later / "live.json").write_text('{"task_id":"live","status":"active","task_path":"tasks/2026-12-25/live"}')
            monkeypatch.setattr(discovery, "_TASK_DISCOVERY_SCANS", OrderedDict())
            assert visit(size) is True
    print("workspace-resume", damage, costs)
    assert max(costs) <= min(costs) + 4


_MOVE_DUE = """
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
store = SchedulerDueIndex(Path(sys.argv[1]))
owner = dict(zip(("provider", "kind", "id"), sys.argv[2:5]))
store.publish_due(owner, float(sys.argv[5]), now=float(sys.argv[6]))
print(json.dumps(store.next_due_at(owner)))
"""


# 函数用途: 已读完同一页、尚未布防时，让独立的 1208 进程把最后一户的日期提前，分别覆盖主库落盘和只写 WAL。
@pytest.mark.parametrize("quiet,wal", ((False, False), (True, True)))
def test_page_rechecks_due_moved_by_another_process(tmp_path, monkeypatch, quiet, wal):
    from contextlib import ExitStack

    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.tests._old_release_trees import child, release_1208

    old = release_1208()
    costs = []
    for count in (5_000, 50_000):
        root = tmp_path / str(count)
        with _gateway(root, count) as (hints, owners, scheduled), ExitStack() as stack:
            path = hints.due_index.path
            key = owners[-1]
            home = root / "owners/providers/feishu/users" / key[-1]
            if wal:
                reader = stack.enter_context(closing(sqlite3.connect(path)))
                reader.execute("BEGIN")
                reader.execute("SELECT 1 FROM scheduler_due_owners LIMIT 1").fetchone()
            with step_looks.one_step():
                hints._prepare_discovery_schedule(owners)
                before = path.stat().st_mtime_ns
                revision = hints._scheduler_changes
                due = scheduled - 3600
                assert child(old, _MOVE_DUE, path, *key, due, scheduled + 1) == due
                assert hints._scheduler_changes == revision
                if wal:
                    assert path.stat().st_mtime_ns == before
                    assert path.with_name(path.name + "-wal").stat().st_size
                result, calls = _file_operations(monkeypatch, lambda: hints.note_quiet_owners([key])
                                                 if quiet else hints.note_owner(key, home))
                costs.append(sum(calls.values()))
                assert hints._armed[key, "scheduler_due"] == due
                assert hints.index.row(key)["next_job_due_at"] == due
                assert (result[key] if quiet else result[1]) == due
    print("moved-due", quiet, wal, costs)
    assert costs[1] <= costs[0] + 12


# 函数用途: 同批安静户中，首户布防涉及活动库写入，不能把此后其他连接的新提交当成页首的值。
def test_quiet_due_changes_between_publications(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import step_looks

    costs = []
    for count in (5_000, 50_000):
        with _gateway(tmp_path / str(count), count) as (hints, owners, scheduled):
            first, last = owners[0], owners[-1]
            revised = scheduled - 1800
            with closing(sqlite3.connect(hints.due_index.path)) as writer, step_looks.one_step():
                with writer:
                    writer.execute("INSERT INTO scheduler_due_owners(provider,owner_kind,owner_id,next_due_at,updated_at) "
                                   "VALUES(?,?,?,?,?)", (*first, scheduled, scheduled))
                hints._prepare_discovery_schedule(owners)
                publish = hints._publish

                # 函数用途: 另一连接只改最后一户，首户已经使用的值不受影响。
                def update_between(owner, kind, due):
                    publish(owner, kind, due)
                    if owner == first:
                        with writer:
                            writer.execute("UPDATE scheduler_due_owners SET next_due_at=? "
                                           "WHERE provider=? AND owner_kind=? AND owner_id=?", (revised, *last))

                monkeypatch.setattr(hints, "_publish", update_between)
                result, calls = _file_operations(monkeypatch, lambda: hints.note_quiet_owners(owners))
                costs.append(sum(calls.values()))
                assert result[first] == hints._armed[first, "scheduler_due"] == scheduled
                assert result[last] == hints._armed[last, "scheduler_due"] == revised
    print("changed-during-publish", costs)
    assert costs[1] <= costs[0] + 8


# 函数用途: 数一页里看一眼、重算签名、完整判定各走了几次。
def _stages(monkeypatch):
    seen = []
    for name, function in (("glance", "_sources_unchanged"), ("signature", "_owner_fact_signature_or_none"),
                           ("facts", "_evaluate_owner_fact_kind")):
        real = getattr(discovery, function)
        monkeypatch.setattr(discovery, function,
                            lambda *args, _real=real, _name=name, **options: seen.append(_name) or _real(*args, **options))
    return seen


# 函数用途: 数据库连接开合会在主文件夹里生成又删掉两个旁边的文件；这不算有变化，真多出一个文件才算。
#   多出任务目录要重判有没有待办；额度只管维护期限，重新登记本人即可。
@pytest.mark.parametrize(("name", "facts"), (("quota.json", 0), ("runs", 1)))
@pytest.mark.parametrize("count", (200, 2_000))
def test_opening_a_database_does_not_wake_its_owner(tmp_path, monkeypatch, count, name, facts):
    with _gateway(tmp_path, count) as (hints, owners, _):
        clock, probe = _clock(monkeypatch), hints.discovery
        for _ in range(3):
            _round(hints, clock, max(0, probe.next_sweep_at - clock.tick) + 1, wake=False)
        assert len(probe._settled) == len(owners) and all(row.watched for row in probe._settled.values())
        homes = [tmp_path / "owners/providers/feishu/users" / key[-1] for key in owners]
        seen = _stages(monkeypatch)

        def lap():
            seen.clear()
            assert _round(hints, clock, probe.next_sweep_at - clock.tick, wake=False) == len(owners)
            return [seen.count(stage) for stage in ("glance", "signature", "facts")]

        for home in homes:
            before = home.stat().st_mtime_ns
            (home / "runtime.db-shm").touch()
            (home / "runtime.db-shm").unlink()
            assert home.stat().st_mtime_ns != before
        clock.now += 5
        assert lap() == [len(owners), 0, 0]
        noted, note = [], probe.note_owner
        monkeypatch.setattr(probe, "note_owner", lambda owner, home: noted.append(home) or note(owner, home))
        changed = homes[0] / name
        changed.mkdir() if name == "runs" else changed.write_text("{}")
        clock.now += 5
        assert lap() == [len(owners), 1, facts] and noted == [homes[0]]
