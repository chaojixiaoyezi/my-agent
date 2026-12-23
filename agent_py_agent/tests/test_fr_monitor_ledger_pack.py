"""主人 12-18 01:1x：新版监控（定时任务）轮次的唤醒两份账结算后打包进本户月段，不再每轮留 4 个散件。

两份账：已处理信封 wake_queue/handled/<wake>.json 与去重记录 wake_queue/dedupe/<thread>.scheduler-run_<run>.json，
各带一把锁。两种渠道（local/main 与合成飞书户）走同一真实调度（建任务、入队发布唤醒、领取、结账、确认处理）、
K0 见证、升代门和 owner 维护入口；不读宿主 home，不启动服务，没有模型和投递。
不重发是第一条：打包前已处理的轮次，打包后、重启后、每一步中断后，回执与发布信号都与原件一样；调度拍不为
已结算轮次再发布唤醒。回退用真实 1208（155d6e71a 的 git archive 导出）与真实 1117（MY_AGENT_B2_LEGACY_EXPORT），
各在独立子进程里跑自己的调度拍、回执和 owner 维护：不发布、不报错；重新升级后新版全部读回。
红（基线 628096103）：启用后 10 个已结算的新轮次经维护后，40 个散件不在原处，回执不变。
"""
from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_wake_publication import published_signal
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.scheduler import service as scheduler_service
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space import kept_files, owner_maintenance
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.kept_helpers import (
    kept_bytes,
    kept_exists,
    kept_json,
    kept_mtime_ns,
    kept_paths,
    kept_text,
    put_kept,
)

GRACE = 3600
STEP = 7200
CHANNELS = ("local_main", "feishu")
FEISHU = "ou_synthetic_wake_pack"
MARK = getattr(scheduler_service, "WAKE_LEDGER_PACK_ORIGIN_KEY", "wake_ledger_pack_origin")
PACK = "agent_py_agent.agent.user_space.wake_ledger_pack"
_REAL_TIME = time.time


class _RealTime:
    """启用流程按真实时钟记启用时刻（文件 mtime 也是真实时钟）；调度时钟只在轮次里往前拨。"""

    def __enter__(self):
        self.saved, time.time = time.time, _REAL_TIME

    def __exit__(self, *exc):
        time.time = self.saved


def _seed(root):
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")


def _home(tmp_path, channel):
    """更新前的家：运行库还在旧代，没有 K0 见证。"""
    home = ensure_my_agent_home(tmp_path.resolve() / "demo")
    main = Path(home.owner_home_dir)
    identity = OwnerIdentity.local_main() if channel == "local_main" else OwnerIdentity.provider_user("feishu", FEISHU)
    paths, root = home, main
    if channel == "feishu":
        owner = ensure_owner_home(home.root, identity)
        paths, root = home_paths_with_owner(home, owner), Path(owner.home_dir)
        _seed(main)
    _seed(root)
    _fast_policy(paths)
    return SimpleNamespace(home=paths, root=root, main=main, channel=channel, identity=identity, base=home.root)


def _fast_policy(paths, **changes):
    policy = json.loads(Path(paths.owner_retention_json).read_text())
    policy["maintenance_interval_seconds"] = 60
    policy.update(changes)
    Path(paths.owner_retention_json).write_text(json.dumps(policy))


def _activate(env):
    """这一版在本户启用：升代，并由首个域导入发布 K0 见证（同 SA-1/SA-5 的夹具）。"""
    with _RealTime():
        _activate_now(env)


def _activate_now(env):
    for root in {env.main, env.root}:
        assert raise_storage_generation(root / "runtime.db")

    def decode(key, raw):
        return (state.Row(key, 1, raw),)

    anchor = env.root / "toy.json"
    anchor.write_bytes(b"{}")
    anchor.chmod(0o600)
    toy = state.Domain("toy", 1, (state.Source("toy.json"),), decode,
                       lambda key, raw: state.canonical_digest(decode(key, raw)),
                       lambda rows: ((r.key, r.value) for r in rows), lambda rows: ())
    assert state.activate(env.root, toy, ready=True).state == "imported"


class _Sched:
    """一户一个监控：真实调度库、服务和会话库；时钟只推进调度时间，不动文件时间。"""

    def __init__(self, env, monkeypatch, store=None):
        self.env = env
        self.clock = [time.time() + 60]
        monkeypatch.setattr(time, "time", lambda: self.clock[0])
        identity = env.identity
        owner = resolve_owner_home(env.base, identity)
        assert Path(owner.home_dir) == env.root
        self.owner = owner
        self.root = Path(store) if store else env.root / "conversations"
        self.store = ConversationStore(self.root)
        self.thread = self.store.threads.get_or_create(dict(
            canonical_user_id=identity.owner_id, channel="tui" if env.channel == "local_main" else "feishu",
            channel_user_id=identity.owner_id, channel_conversation_id="monitor", owner_id=owner.owner_id,
            owner_home=str(owner.home_dir), now=self.clock[0])).thread_id
        self.service = self._service(self.store)
        self.start = self.clock[0] + 10
        job, _ = self.service.repository.create_job(SchedulerJobCreateRequest(
            name="Tile count", prompt="Count blue tiles", thread_id=self.thread,
            schedule={"kind": "every", "every_seconds": STEP, "anchor_at": self.start, "timezone": "UTC"},
            delivery={"mode": "none"}, now=self.clock[0]))
        self.job = job["job_id"]
        self.rounds = 0

    def _service(self, store):
        identity = self.env.identity
        repo = SchedulerRepository(self.owner.scheduler_dir, owner_id=self.owner.owner_id,
                                   owner_kind=identity.owner_kind, owner_provider=identity.provider,
                                   due_owner_id=identity.owner_id)
        return SchedulerService(repo, conversation_store=store, monitor_pool=object(), monitor_jitter_window_seconds=0)

    def round(self, *, settle=True):
        """一轮：调度拍发布唤醒、领取、开工、收尾结账，再确认唤醒已处理。返回 (轮次, 唤醒)。"""
        now = self.clock[0] = self.start + self.rounds * STEP
        self.rounds += 1
        store, repo = self.store, self.service.repository
        wake_id, = self.service.enqueue_ready_runs(now=now)
        signal = store.wakes.pending_one(wake_id)
        claim = self.service.claim_wake(signal, now=now + 1).claim
        run = claim.run_id
        repo.mark_run_running(run, claim.claim_id, now=now + 2)
        lease = store.claims.acquire(dict(thread_id=self.thread, task_id=run, reason=signal.reason, now=now + 2))
        assert store.tasks.update_status(dict(task_id=run, status="completed", now=now + 4)).status == "completed"
        assert store.claims.finish(dict(thread_id=self.thread, claim_id=lease["claim_id"], status="finished",
                                        now=now + 5))
        if not settle:
            # 调度库还持有这一轮（结账前确认了唤醒）：打包不能动它。
            assert store.wakes.mark_handled(wake_id, now=now + 7)
            return run, wake_id, claim
        terminal = self.service.finish(claim, status="done", response="Seven blue tiles.",
                                       delivery_status="not_applicable", model_call_count=0, now=now + 6)
        assert terminal and terminal["run_id"] == run
        assert store.wakes.mark_handled(wake_id, now=now + 7)
        return run, wake_id

    def ledgers(self, rounds):
        """每轮 4 个：已处理信封、去重记录及各自的锁。"""
        storage = self.store.storage
        found = []
        for run, wake, *_ in rounds:
            for body in (storage.wake_handled_dir / f"{wake}.json",
                         storage.wake_dedupe_path(self.thread, f"scheduler-run:{run}")):
                found += [body, body.with_name(body.name + ".lock")]
        return found

    def receipts(self, rounds):
        """重启后的读口：新开会话库，按原键读回执和发布信号。"""
        store = ConversationStore(self.root)
        answers = {}
        for run, *_ in rounds:
            key = f"scheduler-run:{run}"
            signal = published_signal(store.storage, self.thread, key)
            answers[run] = (store.wakes.delivery_receipt(self.thread, key), signal.to_dict() if signal else None)
        return answers

    def next_due(self):
        return self.start + self.rounds * STEP


def _strip_mark(sched, rounds):
    """旧版写的样子：信封与冻结信号都没有本版归属标记（旧版不写它）。"""
    for path in sched.ledgers(rounds)[::2]:
        mtime_ns = kept_mtime_ns(path)
        payload = kept_json(path)
        meta = payload["signal"]["metadata"] if "signal" in payload else payload["metadata"]
        meta.pop(MARK, None)
        put_kept(path, payload, mtime_ns=mtime_ns)


def _stat(paths):
    out = {}
    for p in paths:
        if os.path.isfile(p):
            st = p.stat()
            out[p] = (p.read_bytes(), st.st_mtime_ns, st.st_mode & 0o777)
        elif kept_exists(p):
            st = kept_files.stat(p)
            out[p] = (kept_bytes(p), st.st_mtime_ns, st.st_mode & 0o777)
        else:
            out[p] = None
    return out


def _maintain(env, now, *, ticks=40):
    for _ in range(ticks):
        owner_maintenance.run_owner_retention_if_due(env.home, now=now)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        step = marker.get("storage_maintenance", {}).get("wake_ledger_pack")
        if not isinstance(step, dict) or step.get("pending") is not True:
            return step
    pytest.fail("wake ledger packing did not settle")


def _lookup_rows(env):
    with state._owner(env.root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._file_row_snapshot(owner, ticket) as db:
            return db.execute("SELECT kind,id,revision FROM segment_lookup WHERE kind='wake_ledger'").fetchall()


@pytest.mark.parametrize("channel", CHANNELS)
def test_settled_new_runs_leave_no_loose_wake_ledgers(tmp_path, monkeypatch, channel):
    env = _home(tmp_path, channel)
    sched = _Sched(env, monkeypatch)
    old = [sched.round() for _ in range(2)]
    _strip_mark(sched, old)
    old_before = _stat(sched.ledgers(old))
    assert all(old_before[p] is not None for p in sched.ledgers(old)[::2])
    _activate(env)
    new = [sched.round() for _ in range(10)]
    leaves = sched.ledgers(new)
    assert len(leaves) == 40 and all(kept_exists(p) for p in leaves[::2])
    before = sched.receipts(old + new)
    assert all(receipt == "handled" and signal["status"] == "handled" for receipt, signal in before.values())
    step = _maintain(env, sched.clock[0] + GRACE + 60)
    # 新轮次：散件全部进本户月段；旧存量：原字节、mtime、权限、版本原样；回执与信号逐字段不变。
    assert [p for p in leaves if kept_exists(p)] == []
    assert _stat(sched.ledgers(old)) == old_before
    assert sched.receipts(old + new) == before
    assert step.get("activated_ns", 0) > 0 and len(_lookup_rows(env)) == 20
    # 调度拍不为已结算轮次再发布唤醒（下一轮还没到期）。
    sched.clock[0] = sched.next_due() - 60
    assert sched._service(ConversationStore(env.root / "conversations")).enqueue_ready_runs(now=sched.clock[0]) == []
    assert not kept_paths(env.root / "conversations/wake_queue/normal", "*.json")
    # 再过一天的维护也不碰旧存量；打包件仍读回。
    _maintain(env, sched.clock[0] + 86400)
    assert _stat(sched.ledgers(old)) == old_before
    assert sched.receipts(old + new) == before


@pytest.mark.parametrize("channel", CHANNELS)
def test_publication_and_dispatch_never_open_the_packed_ledgers(tmp_path, monkeypatch, channel):
    """热路径不开 owner_state：本户已有打包件后，新一轮的派发、发布安装、领取、结账和确认，以及普通键的回执，
    一次也不去读打包账；只有已结算轮次的回执读口和残留的根定位才读，读回与原件一样；读不了时显式报错。"""
    import errno
    import importlib

    from agent_py_agent.agent import user_space
    from agent_py_agent.agent.conversation.store_wake_publication import (
        WakeIndexRepairRequired,
        register_task_locator,
        root_wake_pending,
    )
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    env = _home(tmp_path, channel)
    sched = _Sched(env, monkeypatch)
    _activate(env)
    packed = [sched.round() for _ in range(2)]
    before = sched.receipts(packed)
    _maintain(env, sched.clock[0] + GRACE + 60)
    assert [p for p in sched.ledgers(packed) if kept_exists(p)] == []
    pack, real, opens = importlib.import_module(PACK), user_space.read_packed_wake_record, []

    def counting(path):
        located = pack._locate(path)
        if located is not None and (located[0] / "archive/segments/wake_ledger").is_dir():
            opens.append(Path(path).name)  # 这一次会开 owner_state
        return real(path)

    monkeypatch.setattr(user_space, "read_packed_wake_record", counting)
    fresh = sched.round()
    assert sched.store.wakes.delivery_receipt(sched.thread, "task-input:absent") == ""
    assert opens == []
    receipt, current = sched.receipts([fresh])[fresh[0]]
    assert receipt == "handled" and current["status"] == "handled" and opens == []
    # 已结算轮次的回执读口读打包件，结果与打包前逐字段相同。
    assert sched.receipts(packed) == before
    assert opens and set(opens) <= {p.name for p in sched.ledgers(packed)[::2]}
    # 残留的根定位（结案时没删掉）指向已打包的轮次：仍读成已处理，不要求修索引。
    storage = ConversationStore(env.root / "conversations").storage
    run, wake = packed[0]
    signal = published_signal(storage, sched.thread, f"scheduler-run:{run}")
    register_task_locator(storage, signal)
    assert root_wake_pending(storage, (run,), "", 64) is False

    # owner_state 一时读不了：回执读口与原件坏账一样报错（不当成空账、不当成未发布）；根定位要求修索引。
    def unreadable(path):
        raise OSError(errno.EIO, "owner_state busy")

    monkeypatch.setattr(user_space, "read_packed_wake_record", unreadable)
    with pytest.raises(DataCorruptionError, match="unreadable"):
        published_signal(storage, sched.thread, f"scheduler-run:{run}")
    with pytest.raises(WakeIndexRepairRequired):
        root_wake_pending(storage, (run,), "", 64)


@pytest.mark.parametrize("channel", CHANNELS)
def test_young_unsettled_held_and_rollback_era_runs_stay_loose(tmp_path, monkeypatch, channel):
    env = _home(tmp_path, channel)
    _activate(env)
    sched = _Sched(env, monkeypatch)
    era = sched.round()
    _strip_mark(sched, [era])  # 回退期间旧版发布的一轮：没有本版标记
    held = sched.round()
    _fast_policy(env.home, legal_hold_task_ids=[held[0]])
    young = sched.round()
    loose = sched.ledgers([era, held, young])
    before = _stat(loose)
    _maintain(env, sched.clock[0] + 60)  # 第三轮还在宽限内：结算了也不动
    assert _stat(loose) == before
    # 唤醒已确认处理、但调度库还持有这一轮（还没结账）：过了宽限也不动。
    unsettled = sched.round(settle=False)
    everything = sched.ledgers([era, held, young, unsettled[:2]])
    before = _stat(everything)
    _maintain(env, sched.clock[0] + GRACE + 120)
    assert [p for p in sched.ledgers([young]) if kept_exists(p)] == []
    assert _stat(sched.ledgers([era, held, unsettled[:2]])) == {p: before[p] for p in sched.ledgers([era, held, unsettled[:2]])}
    # 结账离开调度库后，下一轮维护才打包它；保全的一轮与旧版发布的一轮始终原样留着。
    sched.service.finish(unsettled[2], status="done", response="late", delivery_status="not_applicable",
                         model_call_count=0, now=sched.clock[0] + GRACE + 180)
    _maintain(env, sched.clock[0] + 3 * GRACE)
    assert [p for p in sched.ledgers([unsettled[:2]]) if kept_exists(p)] == []
    assert _stat(sched.ledgers([era, held])) == {p: before[p] for p in sched.ledgers([era, held])}


class _Killed(BaseException):
    """模拟进程在打包中途被杀：不被任何 except Exception 吞掉。"""


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("stage", ["after_append", "after_publish", "dedupe_unlinked", "handled_unlinked"])
def test_crash_at_each_step_then_rerun_keeps_every_receipt(tmp_path, monkeypatch, channel, stage):
    import importlib

    env = _home(tmp_path, channel)
    sched = _Sched(env, monkeypatch)
    old = [sched.round()]
    _strip_mark(sched, old)
    old_before = _stat(sched.ledgers(old))
    _activate(env)
    new = [sched.round() for _ in range(3)]
    before = sched.receipts(old + new)
    pack = importlib.import_module(PACK)
    if stage in ("after_append", "after_publish"):
        target = (pack.SegmentStore, "_publish")
    elif kept_files.active_ref(sched.ledgers(new)[0]) is not None:
        target = (kept_files, "remove")
    else:
        target = (pack, "unlink_verified_leaf")
    real = getattr(*target)
    calls = []

    def killed(*args, **kwargs):
        calls.append(True)
        armed = {"after_append": 1, "after_publish": 1, "dedupe_unlinked": 1, "handled_unlinked": 2}[stage]
        if len(calls) < armed:
            return real(*args, **kwargs)
        if len(calls) > armed:
            return real(*args, **kwargs)
        if stage != "after_append":
            real(*args, **kwargs)
        raise _Killed(stage)

    monkeypatch.setattr(*target, killed)
    now = sched.clock[0] + GRACE + 60
    with pytest.raises(_Killed):
        _maintain(env, now)
    monkeypatch.setattr(*target, real)
    # 中断后（重跑前）：每轮回执与信号都和原件一样，没有一轮看起来没发过。
    assert sched.receipts(old + new) == before
    _maintain(env, now + 300)
    _maintain(env, now + 600 + GRACE)
    assert [p for p in sched.ledgers(new) if kept_exists(p)] == []
    assert _stat(sched.ledgers(old)) == old_before
    assert sched.receipts(old + new) == before
    rows = _lookup_rows(env)
    assert len(rows) == len({(kind, key) for kind, key, _ in rows}) == 2 * len(new)


@pytest.mark.parametrize("channel", CHANNELS)
def test_old_stock_lap_is_bounded_and_idle_ticks_cost_under_a_millisecond(tmp_path, monkeypatch, channel):
    from agent_py_agent.agent.user_space import wake_ledger_pack as pack

    env = _home(tmp_path, channel)
    sched = _Sched(env, monkeypatch)
    old = [sched.round() for _ in range(30)]
    _strip_mark(sched, old)
    old_before = _stat(sched.ledgers(old))
    _activate(env)
    now = sched.clock[0] + GRACE + 60

    def lap(prior, when):
        slices = []
        while True:
            start = time.perf_counter()
            prior = pack.pack_wake_ledgers_slice(env.home, prior, now=when)
            slices.append((time.perf_counter() - start, prior.get("packed", 0)))
            if not prior.get("pending"):
                return prior, slices
            assert len(slices) < 40

    # 只有旧存量：整轮几页走完，只 stat 不读正文、不打包、不开写门。
    prior, slices = lap({}, now)
    assert sum(n for _, n in slices) == 0 and max(cost for cost, _ in slices) < 0.5, slices
    assert _stat(sched.ledgers(old)) == old_before and not (env.root / "archive/segments/wake_ledger").exists()
    # 新轮次：每页最多打包 _WAKE_LEDGER_PAGE_PAIR_COUNT 对，多拍走完。
    new = [sched.round() for _ in range(10)]
    now = sched.clock[0] + GRACE + 60
    prior, slices = lap({k: v for k, v in prior.items() if k == "activated_ns"}, now)
    assert sum(n for _, n in slices) == 10 and max(n for _, n in slices) <= pack._WAKE_LEDGER_PAGE_PAIR_COUNT, slices
    assert [p for p in sched.ledgers(new) if kept_exists(p)] == []
    assert _stat(sched.ledgers(old)) == old_before
    # 一轮走完后的空闲拍：100 拍中位数不到 1 毫秒。
    idle = []
    for index in range(100):
        start = time.perf_counter()
        pack.pack_wake_ledgers_slice(env.home, prior, now=now + index)
        idle.append(time.perf_counter() - start)
    assert statistics.median(idle) < 0.001, statistics.median(idle)
    print(f"old-stock slices={len(slices)} pack_ms={[round(c * 1000) for c, _ in slices]} "
          f"idle_p50_us={statistics.median(idle) * 1e6:.0f}")


@pytest.mark.parametrize("channel", CHANNELS)
def test_packed_records_retire_with_their_segment_after_fourteen_days(tmp_path, monkeypatch, channel):
    from agent_py_agent.agent.conversation.store_ledger_retention import HANDLED_WAKE_RETENTION_DAYS

    # 打包件的段留存直接用原件的 14 天规则，本模块不另设时长。
    assert HANDLED_WAKE_RETENTION_DAYS == 14
    env = _home(tmp_path, channel)
    sched = _Sched(env, monkeypatch)
    _activate(env)
    new = [sched.round() for _ in range(3)]
    now = sched.clock[0] + GRACE + 60
    _maintain(env, now)
    before = sched.receipts(new)
    assert len(_lookup_rows(env)) == 6
    # 13 天：段还在，回执照旧。
    _maintain(env, now + 13 * 86400)
    assert sched.receipts(new) == before and len(_lookup_rows(env)) == 6
    # 满 14 天（从打包算，不早于原规则从处理时算）：整段退役，同原件被 14 天规则成对删掉一样读为空。
    step = _maintain(env, now + 14 * 86400 + 60)
    assert _lookup_rows(env) == [] and step.get("retired_segments") == 1
    assert all(value == ("", None) for value in sched.receipts(new).values())
    assert not list((env.root / "archive/segments/wake_ledger").rglob("*.jsonl"))



@pytest.mark.parametrize("channel", CHANNELS)
def test_an_interrupted_unindex_is_finished_before_either_rule_deletes(tmp_path, monkeypatch, channel):
    """确认处理时去定位没做完（mark_handled 在去定位前中断），根定位还指着这一轮：打包和原 14 天规则删原件前，
    都在同一发布门内补做去定位；原件删了、段退役了，根查询仍答“无待办”，不要求修索引。定位库忙时两条规则都
    保留原件和定位，下一片再删。"""
    import sqlite3
    from contextlib import closing
    from dataclasses import replace

    from agent_py_agent.agent.conversation import store_ledger_retention as retention
    from agent_py_agent.agent.conversation import store_wakes
    from agent_py_agent.agent.conversation.store_wake_publication import root_wake_pending
    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        validate_lane_receipt,
    )

    env = _home(tmp_path, channel)
    sched = _Sched(env, monkeypatch)
    _activate(env)
    with monkeypatch.context() as patch:
        patch.setattr(store_wakes, "remove_task_locator", lambda storage, signal: None)
        marked, plain = sched.round(), sched.round()
    _strip_mark(sched, [plain])  # 没有本版标记：打包不收，归原 14 天规则
    storage = sched.store.storage
    index = env.root / "runtime.db"
    runs = (marked[0], plain[0])

    def located(run):
        with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT count(*) FROM wake_root_locators WHERE root_key='conversations' AND root=?",
                (run,),
            ).fetchone()[0]

    assert [located(run) for run in runs] == [1, 1]
    assert root_wake_pending(storage, runs, "", 64) is False
    now = sched.clock[0] + GRACE + 60
    from agent_py_agent.agent import user_space
    from agent_py_agent.agent.user_space import wake_ledger_pack

    real_pack_slice = wake_ledger_pack.pack_wake_ledgers_slice

    def busy_pack_slice(*args, **kwargs):
        holder = sqlite3.connect(index, isolation_level=None, timeout=0)
        try:
            holder.execute("BEGIN IMMEDIATE")  # 定位库正被别处写着
            return real_pack_slice(*args, **kwargs)
        finally:
            holder.close()

    with monkeypatch.context() as patch:
        patch.setattr(user_space, "pack_wake_ledgers_slice", busy_pack_slice, raising=False)
        _maintain(env, now)
    assert all(kept_exists(p) for p in sched.ledgers([marked])[::2]) and located(marked[0]) == 1
    _maintain(env, now + 86400)
    assert [p for p in sched.ledgers([marked]) if kept_exists(p)] == [] and located(marked[0]) == 0
    assert root_wake_pending(storage, runs, "", 64) is False
    # 原 14 天规则（不打包的那一轮）：删去重记录和信封前同样补做去定位。
    request = StorageLaneRequest("conversation_ledgers", env.home, now + 15 * 86400, {},
                                 StorageLaneBudget(16, None, None), False, False, None, None)
    for _ in range(256):
        receipt = validate_lane_receipt(retention.maintain_conversation_ledgers_lane(request))
        request = replace(request, cursor=json.loads(json.dumps(receipt["cursor"])))
        if not any(kept_exists(p) for p in sched.ledgers([plain])[::2]):
            break
    assert not any(kept_exists(p) for p in sched.ledgers([plain])[::2]) and located(plain[0]) == 0
    # 段退役后同样：没有指向空处的定位。隔了两周，头一天只记日期，第二天起照常清。
    _maintain(env, now + 15 * 86400)
    _maintain(env, now + 16 * 86400)
    assert _lookup_rows(env) == [] and root_wake_pending(storage, runs, "", 64) is False



def test_discovery_pages_are_bounded_and_every_page_moves_on(tmp_path, monkeypatch):
    """549：大目录时，一页只按目录物理续点一批批读，逐个查看的名字不超过本页额度；即使一开页就过了时限，
    每页也至少看完一批、续点往前走，一轮在有限页内走完，每个名字恰好看一次（不排序、不先列全目录）。"""
    from agent_py_agent.agent.user_space import wake_ledger_pack as pack

    directory = tmp_path / "conversations/wake_queue/handled"
    directory.mkdir(parents=True)
    total = 2 * pack._WAKE_LEDGER_PAGE_ENTRIES + 5
    for n in range(total):
        (directory / f"old-{n:05}.json").write_bytes(b"{}")
    activated = time.time_ns() + 10**12  # 全是启用前的旧存量：只 stat，不读
    seen, real = [], pack._candidate

    def counting(page, name):
        seen.append(name)
        return real(page, name)

    monkeypatch.setattr(pack, "_candidate", counting)
    page = pack._Page(tmp_path, time.time(), time.monotonic() + 60, activated, set())
    walk, done = pack._discover(page, {})
    assert not done and 0 < len(seen) <= pack._WAKE_LEDGER_PAGE_ENTRIES
    assert page.entries <= pack._WAKE_LEDGER_PAGE_ENTRIES + pack._WAKE_LEDGER_DISCOVERY_BATCH_COUNT + 1
    pages = 1
    while not done:
        before = len(seen)
        page = pack._Page(tmp_path, time.time(), time.monotonic() - 1, activated, set())
        walk, done = pack._discover(page, json.loads(json.dumps(walk)))
        assert done or len(seen) - before >= pack._WAKE_LEDGER_DISCOVERY_BATCH_COUNT
        pages += 1
        assert pages <= total
    assert walk == {} and sorted(seen) == sorted(p.name for p in directory.iterdir())


@pytest.mark.parametrize("channel", CHANNELS)
def test_workspace_session_stores_are_packed_and_read_back_too(tmp_path, monkeypatch, channel):
    """主控 12-18 05:5x：SimpleAgent 真实路径的监控轮次记在工作区会话库（workspace/runtime/workspaces/<名>/
    conversations），发现只扫户级库时这些两份账永远留散件。红：16 个散件一个不动。绿：户级库扫完再按目录续点逐个扫
    工作区库，新轮次同样打包、删净，回执与信号读回不变；打包件的相对路径带工作区前缀。一页只打一对时，续点跨库
    也一页页往前走。"""
    from agent_py_agent.agent.user_space import wake_ledger_pack as pack

    monkeypatch.setattr(pack, "_WAKE_LEDGER_PAGE_PAIR_COUNT", 1)
    env = _home(tmp_path, channel)
    spaces = env.root / "workspace/runtime/workspaces"
    for name in ("empty-000000000000", "other-111111111111"):
        (spaces / name / "conversations/wake_queue/handled").mkdir(parents=True)
    sched = _Sched(env, monkeypatch, store=spaces / "main-0123456789ab/conversations")
    _activate(env)
    new = [sched.round() for _ in range(4)]
    leaves = sched.ledgers(new)
    assert len(leaves) == 16 and all(kept_exists(p) for p in leaves[::2])
    before = sched.receipts(new)
    assert all(receipt == "handled" and signal["status"] == "handled" for receipt, signal in before.values())
    _maintain(env, sched.clock[0] + GRACE + 60)
    assert [p for p in leaves if kept_exists(p)] == []
    assert sched.receipts(new) == before
    rows = _lookup_rows(env)
    assert len(rows) == 8 and all(
        row[1].startswith("workspace/runtime/workspaces/main-0123456789ab/conversations/wake_queue/") for row in rows)


@pytest.mark.parametrize("channel", CHANNELS)
def test_linked_or_unopenable_workspace_stores_are_counted_and_skipped(tmp_path, monkeypatch, channel):
    """主控 12-18 07:5x（SA-10 报告）：工作区会话库被换成符号链接时，91a8ba623 的工作区续扫在本模块抛
    NoFollowPathError，这一户每一拍 owner 维护都失败。红（3e5964612）：维护抛错。绿：符号链接库与打不开的库各记
    kept 的 store_unopenable:<类型>，不跟随、不读、不删，接着扫下一个库；其余库照常打包，每一拍维护都不抛错。"""
    env = _home(tmp_path, channel)
    spaces = env.root / "workspace/runtime/workspaces"
    outside = tmp_path / "elsewhere/conversations"
    (outside / "wake_queue/handled").mkdir(parents=True)
    (outside / "wake_queue/handled/outside.json").write_text("{}")
    (spaces / "linked-222222222222").mkdir(parents=True)
    (spaces / "linked-222222222222/conversations").symlink_to(outside, target_is_directory=True)
    locked = spaces / "locked-333333333333/conversations/wake_queue/handled"
    locked.mkdir(parents=True)
    (locked / "inside.json").write_text("{}")
    sched = _Sched(env, monkeypatch, store=spaces / "main-0123456789ab/conversations")
    _activate(env)
    new = [sched.round() for _ in range(4)]
    leaves = sched.ledgers(new)
    before = sched.receipts(new)
    kept, now = {}, sched.clock[0] + GRACE + 60
    from agent_py_agent.agent import user_space
    from agent_py_agent.agent.user_space import wake_ledger_pack

    real_slice, mode = wake_ledger_pack.pack_wake_ledgers_slice, locked.stat().st_mode & 0o777

    # 只在唤醒账打包这一步里把库锁成列不了：owner 配额对账（owner_quota._sorted_quota_entries）遇到列不了的
    # 目录同样整拍报错，那是另一处问题，单独报给主控，不在本用例里。
    def locked_slice(*args, **kwargs):
        locked.chmod(0)
        try:
            return real_slice(*args, **kwargs)
        finally:
            locked.chmod(mode)

    monkeypatch.setattr(user_space, "pack_wake_ledgers_slice", locked_slice, raising=False)
    for _ in range(40):
        owner_maintenance.run_owner_retention_if_due(env.home, now=now)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        step = marker["storage_maintenance"]["wake_ledger_pack"]
        assert isinstance(step.get("kept"), dict), step
        for code, count in step["kept"].items():
            kept[code] = kept.get(code, 0) + count
        if step["pending"] is not True:
            break
    assert [p for p in leaves if kept_exists(p)] == [] and sched.receipts(new) == before
    assert kept.get("store_unopenable:NoFollowPathError", 0) >= 1, kept
    assert kept.get("store_unopenable:PermissionError", 0) >= 1, kept
    assert (spaces / "linked-222222222222/conversations").is_symlink()
    assert (outside / "wake_queue/handled/outside.json").read_text() == "{}"
    assert kept_text(locked / "inside.json") == "{}"


# ---- 回退到 1208 / 1117 再重新升级 ----

_OLD = r"""
import json, sys
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path.cwd().resolve())
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
buf = json.load(sys.stdin)
home = Path(buf['home'])
ident = OwnerIdentity.local_main() if buf['channel'] == 'local_main' else OwnerIdentity.provider_user('feishu', buf['owner'])
owner = resolve_owner_home(home, ident)
paths = home_paths_with_owner(home_paths(home), owner)
root = Path(paths.owner_home_dir)
assert root == Path(buf['root']), (root, buf['root'])
store = ConversationStore(root / 'conversations')
repo = SchedulerRepository(owner.scheduler_dir, owner_id=owner.owner_id, owner_kind=ident.owner_kind,
                           owner_provider=ident.provider, due_owner_id=ident.owner_id)
service = SchedulerService(repo, conversation_store=store, monitor_pool=object(), monitor_jitter_window_seconds=0)
out = {'receipts': [store.wakes.delivery_receipt(buf['thread'], 'scheduler-run:' + run) for run in buf['runs']]}
out['published'] = service.enqueue_ready_runs(now=buf['now'])
queue = root / 'conversations' / 'wake_queue'
out['pending'] = sorted(p.name for kind in ('urgent', 'normal') for p in (queue / kind).glob('*.json'))
out['dedupe'] = sorted(p.name for p in (queue / 'dedupe').glob('*.json') if any(r in p.name for r in buf['runs']))
result = run_owner_retention_if_due(paths, now=buf['now'])
out['maintained'] = [bool(result.ran), str(result.status)]
print(json.dumps(out))
"""


def _old_tree(env_name, default):
    tree = os.environ.get(env_name, default)
    return Path(tree).resolve() if tree and (Path(tree) / "agent_py_agent" / "agent").is_dir() else None


_RELEASES = [("1208", _old_tree("MY_AGENT_RELEASE_1208_EXPORT", "/private/tmp/xh/exp/rel1208-155d6e71a")),
             ("1117", _old_tree("MY_AGENT_B2_LEGACY_EXPORT", ""))]


def _old(tree, env, **data):
    payload = dict(home=str(env.base), channel=env.channel, owner=env.owner_id, root=str(env.root), **data)
    base = {"PATH": "/usr/bin:/bin", "HOME": str(Path(env.base).parent), "MY_AGENT_HOME": str(env.base),
            "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD], cwd=tree, env=base,
                          input=json.dumps(payload), capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _toy_env(tmp_path, monkeypatch, channel):
    """与 test_storage_wiring 同一替身安装：真实启用流程升代并发布 K0 见证，真实 export-back --all 交接回旧代。"""
    from agent_py_agent.tests import test_storage_wiring as wiring

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    key = wiring.LOCAL if channel == "local_main" else wiring.USER
    ctx.before = {wiring.LOCAL: wiring.seed(ctx.home, wiring.LOCAL, None)}
    if channel == "feishu":
        ctx.before[key] = wiring.seed(ctx.home, key, "2")
    home = ensure_my_agent_home(ctx.home)
    owner_id = key.rsplit("/", 1)[-1]
    identity = OwnerIdentity.local_main() if channel == "local_main" else OwnerIdentity.provider_user("feishu", owner_id)
    owner = ensure_owner_home(ctx.home, identity) if channel == "feishu" else resolve_owner_home(ctx.home, identity)
    paths = home_paths_with_owner(home, owner)
    _fast_policy(paths)
    root = Path(paths.owner_home_dir)
    assert root == ctx.home / "owners" / key
    env = SimpleNamespace(home=paths, root=root, main=ctx.home / "owners" / wiring.LOCAL, channel=channel,
                          identity=identity, base=ctx.home, owner_id=owner_id)
    return ctx, env, wiring


def _convert_for_1117(env):
    """1117 另需新版离线转换（发行指南 (a)/1117 第 3 步）；旧代户只做预览。"""
    from agent_py_agent.cli.prepare_runtime_db_rollback import main

    for root in sorted({env.main, env.root}):
        for apply in (False, True):
            out = StringIO()
            with redirect_stdout(out):
                code = main(["--owner-home", str(root), "--skip-gateway", *(["--apply"] if apply else [])])
            receipt = json.loads(out.getvalue())
            assert code == 0 and receipt["state"] in ("preview", "ready"), receipt


def _segments(root):
    base = root / "archive" / "segments" / "wake_ledger"
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(base.rglob("*.jsonl"))} if base.exists() else {}


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name,tree", _RELEASES, ids=[name for name, _ in _RELEASES])
def test_rollback_resends_nothing_and_reupdate_reads_everything(tmp_path, monkeypatch, channel, name, tree):
    if tree is None:
        pytest.skip(f"{name} source export not available")
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    sched = _Sched(env, monkeypatch)
    old = [sched.round()]
    _strip_mark(sched, old)
    old_before = _stat(sched.ledgers(old))
    # 更新：真实启用流程升代、发布见证；之后的新轮次结算满宽限后打包。
    with _RealTime():
        wiring.finish(ctx)
    new = [sched.round() for _ in range(3)]
    before = sched.receipts(old + new)
    _maintain(env, sched.clock[0] + GRACE + 60)
    assert [p for p in sched.ledgers(new) if kept_exists(p)] == [] and _stat(sched.ledgers(old)) == old_before
    parts = _segments(env.root)
    assert parts
    # 回退：真实 export-back --all 交接回旧代（替身只代安装与停服），1117 另做离线转换。
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    if name == "1117":
        _convert_for_1117(env)
    runs = [run for run, _ in old + new]
    seen = _old(tree, env, thread=sched.thread, runs=runs, now=sched.next_due() - 60)
    # 旧版：旧存量回执照常是 handled；已打包的新轮次看不到、读为空，不抛错。调度拍不发布任何唤醒，
    # 不为任何一轮重建去重记录；它自己的 owner 维护照常跑完。
    assert seen["receipts"] == ["handled"] + [""] * len(new), seen
    assert seen["published"] == [] and seen["pending"] == [], seen
    assert seen["dedupe"] == [sched.ledgers(old)[2].name], seen
    assert seen["maintained"][0] is True, seen
    assert _segments(env.root) == parts and _stat(sched.ledgers(old)) == old_before
    # 重新升级：同一启用流程再升代；新版读回全部（新轮次来自分片，旧存量照旧）。
    with _RealTime():
        wiring.finish(ctx)
    assert sched.receipts(old + new) == before
    _maintain(env, sched.clock[0] + 2 * GRACE + 120)
    assert sched.receipts(old + new) == before and _stat(sched.ledgers(old)) == old_before
