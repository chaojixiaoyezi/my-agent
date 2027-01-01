"""主人 12-18 01:1x：新监控运行结算后，任务记录（TaskLink 与它的 JSON 锁）和历史成员成对打包进本户月段，每轮不留散件。

两种渠道（local/main 与合成飞书户）走同一真实调度入队/领取/建链、后台领取、状态收口和 owner 维护入口；不读宿主 home。
旧调度根记录也打包，普通提问留散件。读者原件缺失才读打包件；迟到写放回散件再改，新散件为准。
回退用本地 Git 归档的 1208 和 20261226.3，另可指定 1117。旧读者按各自的成员可见性列页。
红（基线 628096103）：启用后 10 个已结算的新监控运行经维护后，30 个记录/锁/成员原件仍在原处。
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import uuid
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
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
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    FinishRunWorkspaceRequest,
    ensure_run_workspace,
    finish_run_workspace,
)

GRACE = 3600
CHANNELS = ("local_main", "feishu")
FEISHU = "ou_synthetic_monitor_pack"
PACK = "agent_py_agent.agent.user_space.task_record_pack"
# 真实运行的任务链接写在工作区会话库（workspace/runtime/workspaces/<scope>/conversations），不在户级会话库。
SCOPE = "main-0123456789ab"
WHERE = ("owner", "workspace")
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"


def _seed(root):
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")


def _attach(env, paths, owner, ident, where="owner"):
    env.home, env.root, env.ident = paths, Path(paths.owner_home_dir), ident
    policy = json.loads(Path(paths.owner_retention_json).read_text())
    policy["maintenance_interval_seconds"] = 60
    Path(paths.owner_retention_json).write_text(json.dumps(policy))
    env.store_rel = "conversations" if where == "owner" else f"workspace/runtime/workspaces/{SCOPE}/conversations"
    env.store = ConversationStore(env.root / env.store_rel)
    env.works = {}
    env.thread = env.store.threads.get_or_create({
        "canonical_user_id": ident.owner_id, "channel": "tui" if env.channel == "local_main" else "feishu",
        "channel_conversation_id": "monitor", "channel_user_id": ident.owner_id, "now": time.time() - 30,
        "owner_id": owner.owner_id, "owner_home": str(env.root)}).thread_id
    env.repo = SchedulerRepository(owner.scheduler_dir, owner_id=owner.owner_id, owner_kind=ident.owner_kind,
                                   owner_provider=ident.provider, due_owner_id=ident.owner_id)
    # 不提供任何执行器：只走调度入队、领取和收口，不起监控线程池。
    env.service = SchedulerService(env.repo, conversation_store=env.store, monitor_jitter_window_seconds=0,
                                   monitor_pool=object())
    return env


def _home(tmp_path, channel, where="owner"):
    """更新前的家：运行库还在旧代，没有 K0 见证。where 选调度写任务链接的会话库（户级或工作区）。"""
    base = ensure_my_agent_home(tmp_path.resolve() / "demo")
    main = Path(base.owner_home_dir)
    ident = OwnerIdentity.local_main() if channel == "local_main" else OwnerIdentity.provider_user("feishu", FEISHU)
    owner = resolve_owner_home(base.root, ident) if channel == "local_main" else ensure_owner_home(base.root, ident)
    paths = home_paths_with_owner(base, owner)
    if channel == "feishu":
        _seed(main)
    _seed(Path(paths.owner_home_dir))
    return _attach(SimpleNamespace(channel=channel, main=main), paths, owner, ident, where)


def _activate(env, *, main_active=False):
    """这一版在本户启用：升代，并由首个域导入发布 K0 见证（同 SA-1/SA-5 的夹具）。"""
    for root in ({env.root} if main_active else {env.main, env.root}):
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


def _run(env, n, *, settle=True, link="completed", scheduler_done=True, workspace=False):
    """一个监控一轮：真实调度入队、领取（建链并写打包归属）、后台领取、链接收口、调度收尾、wake 已处理。"""
    now = time.time()
    job = env.repo.create_job(SchedulerJobCreateRequest(
        name=f"Count blue tiles {n}", prompt="Count blue tiles", thread_id=env.thread,
        schedule={"kind": "every", "every_seconds": 86400, "anchor_at": now - 1, "timezone": "UTC"},
        delivery={"mode": "none"}, now=now - 5))[0]
    wakes = [wake for wake in env.service.enqueue_ready_runs(now=now)
             if env.store.wakes.pending_one(wake).metadata.get("scheduler_job_id") == job["job_id"]]
    assert len(wakes) == 1, wakes
    signal = env.store.wakes.pending_one(wakes[0])
    result = env.service.claim_wake(signal, now=now + 0.1)
    assert result.status == "claimed", result.status
    claim = result.claim
    env.repo.mark_run_running(claim.run_id, claim.claim_id, now=now + 0.2)
    background = env.store.claims.acquire({"thread_id": env.thread, "task_id": claim.run_id,
                                           "reason": signal.reason, "now": now + 0.2})
    assert background and background["status"] == "running"
    if workspace:
        task = claim.run_id
        key = hashlib.sha256(task.encode()).hexdigest()[:24]
        paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
            home=env.root, template=f"runs/{{date}}/{key}", task_name="count-blue-tiles",
            user_prompt="Count blue tiles", request_id=task, run_id=task, task_id=task, owner_id=env.home.owner_id,
            owner_home=str(env.root), source="background_main_agent", task_link_store=env.store_rel))
        assert finish_run_workspace(FinishRunWorkspaceRequest(root=paths.root, request_id=task, run_id=task,
                                                              task_id=task, status="DONE")) is not None
        env.works[task] = paths.root / "work"
    if settle:
        assert env.store.tasks.update_status({"task_id": claim.run_id, "status": link,
                                              "now": now + 0.3}).status == link
        assert env.store.claims.finish({"thread_id": env.thread, "claim_id": background["claim_id"],
                                        "status": "finished", "now": now + 0.4})
        if not scheduler_done:
            return claim.run_id
        done = env.service.finish(claim, status="done", response="Seven blue tiles.",
                                  delivery_status="not_applicable", now=now + 0.5, model_call_count=0)
        assert done and done["status"] == "done"
        assert env.store.wakes.mark_handled(wakes[0], now=now + 0.6)
    return claim.run_id


def _files(env, ids):
    """每轮 3 个：任务记录、它的 JSON 锁、历史成员。"""
    history = task_history.history_root(env.store.storage.thread_path(env.thread))
    found = []
    for task in ids:
        record = env.store.storage.task_path(task)
        found += [record, record.with_name(record.name + ".lock"), history.joinpath(*task_history._member_parts(task))]
    return found


def _stat(paths):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode & 0o777) if p.exists() else None
            for p in paths}


def _heal(env):
    pruned, cursor = 0, None
    for _ in range(64):
        thread = env.store.threads.load_report(env.thread)[0]
        result = env.store.tasks.heal_broken_links(thread, cursor=cursor)
        pruned += result["pruned_task_ids"]
        if result["complete"]:
            return pruned
        cursor = result["cursor"]
    pytest.fail("heal did not finish")


def _readers(env, ids):
    """控制面、调度、/status 与恢复扫描经过的同一组任务读口。"""
    from agent_py_agent.agent.owner_wake_discovery import _task_run_link_snapshot

    tasks, thread = env.store.tasks, env.thread
    links, errors = tasks.list_report(thread)
    context, context_errors, warnings, coverage = tasks.context_report(thread)
    rows = {
        "list": [link.to_dict() for link in links], "list_errors": errors,
        "context": [link.to_dict() for link in context], "context_errors": context_errors,
        "warnings": warnings, "coverage": coverage,
        "page": tasks.task_ids_page(thread), "all": list(tasks.iter_task_ids(thread)),
        "active": [link.task_id for link in tasks.active_report(thread)[0]],
        "recent": list(task_history.recent(env.store.storage.thread_path(thread),
                                           env.store.threads.load_report(thread)[0])),
    }
    for task in ids:
        link, error = tasks.load_report(task)
        rows[task] = (link.to_dict(), error, tasks.link_report(thread, task)[0].to_dict(),
                      tasks.contains_task(thread, task), tasks.thread_for(task).thread_id,
                      sorted(_task_run_link_snapshot([env.store], task)[0]))
    return rows


def _maintain(env, now, *, ticks=40):
    for _ in range(ticks):
        owner_maintenance.run_owner_retention_if_due(env.home, now=now)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        step = marker.get("storage_maintenance", {}).get("task_record_pack")
        if not isinstance(step, dict) or step.get("pending") is not True:
            return step
    pytest.fail("task record packing did not settle")


def _rows(env):
    with state._owner(env.root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._file_row_snapshot(owner, ticket) as db:
            return db.execute("SELECT kind,id,revision FROM segment_lookup WHERE kind IN "
                              "('task_record','task_member') ORDER BY kind,id,revision").fetchall()


def _strip_mark(env, task, days=31):
    """旧版写或重写过的记录：同样的字段，只是没有本版归属标记。"""
    path = env.store.storage.task_path(task)
    payload = json.loads(path.read_text())
    assert payload.pop("pack_origin") == "monitor_run.v1"
    path.write_text(json.dumps(payload))
    _age(env, task, days)


def _age(env, task, days):
    """旧版写的记录和成员，最后一次改动在这么多天以前。"""
    then = time.time() - days * 86400
    for file in _files(env, [task]):
        if file.exists():
            os.utime(file, (then, then))


def _old_pairs(env, count):
    from agent_py_agent.agent.conversation.models import ThreadTaskLink

    ids = ["srun_" + uuid.uuid4().hex for _ in range(count)]
    task_history.initialize(env.store.storage.thread_path(env.thread), SimpleNamespace(task_ids=ids, active_task_ids=()))
    for task in ids:
        link = ThreadTaskLink(env.thread, task, "监控", "completed", time.time() - 86400)
        env.store.storage.task_path(task).write_text(json.dumps(link.to_dict()))
    env.store.tasks.update_thread_index(env.thread, ids[-1], "completed", time.time())
    for task in ids:
        _age(env, task, 31)
    return ids


def test_upgrade_three_people(tmp_path):
    from agent_py_agent.agent.gateway_parts.older_data_pass import OlderDataPass

    main = _home(tmp_path, "local_main", "workspace")
    people, orphans = [main], []
    for i in range(2):
        ident = OwnerIdentity.provider_user("feishu", FEISHU + str(i))
        owner = ensure_owner_home(main.home.root, ident)
        _seed(owner.home_dir)
        people.append(_attach(SimpleNamespace(channel="feishu", main=main.root),
                              home_paths_with_owner(main.home, owner), owner, ident, WHERE[i]))
    for env in people:
        env.ids = _old_pairs(env, 1000 if env is main else 500)
        env.files = _files(env, env.ids)
        for lock in env.files[1::3]:
            lock.touch()
        for pattern in ("threads/.channel-{}", "threads/.thread-{}.json.agent-thread", "threads/{}.admission",
                        "tasks/.{}.transition", "agent_transcript_events/{}.jsonl", "subagent_tool_approvals/run/{}.json",
                        "memory_archive/snapshots/{}.json", "data/context/{}", "data/channel-delivery/sent/{}.json",
                        "workspace/runtime/services/gateway/input_receipts/{}.json"):
            root = env.root if pattern.startswith(("memory_archive/", "data/", "workspace/")) else env.store.storage.root
            for i in range(100):
                lock = root / (pattern.format(hashlib.sha256(str(i).encode()).hexdigest()) + ".lock")
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.touch()
                orphans.append(lock)
        _activate(env, main_active=env is not main)
    files = [path for env in people for path in env.files]
    assert len(orphans) == 3000 and len(files) == 6000 and all(p.exists() for p in files + orphans)
    older = OlderDataPass(main.root / "workspace/runtime/services/gateway", main.home.owners_dir, main.root, print)
    older.before_opening(print)
    assert all(p.exists() for p in orphans + files)
    older.run(threading.Event())
    assert not any(p.exists() for p in orphans) and all(p.exists() for p in files)
    for env in people:
        started, step = time.perf_counter(), {}
        for index in range(len(env.ids) * 2):
            with kept_files.working_on(env.root):
                step = importlib.import_module(PACK).pack_task_records_slice(env.home, step, now=time.time() + GRACE + 60)
            if not step["pending"]:
                break
        print(env.channel, len(env.ids), index + 1, time.perf_counter() - started)
        assert not any(p.exists() for p in env.files) and len(_rows(env)) == 2 * len(env.ids)
        assert list(env.store.tasks.iter_task_ids(env.thread)) == env.ids


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("count", [1000, 10000])
def test_old_round_page_cost_and_continuation(tmp_path, monkeypatch, channel, count):
    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.tests.test_b2w2_lead_maintenance_continuation import _context

    env = _home(tmp_path, channel, "workspace")
    _old_pairs(env, count)
    _activate(env)
    pack = importlib.import_module(PACK)
    reads, read = [], pack._read_leaf

    def observe(*args):
        reads.append(args[2])
        return read(*args)

    monkeypatch.setattr(pack, "_read_leaf", observe)
    monkeypatch.setattr(pack, "_TASK_RECORD_PACK_PAGE_MS", 60000)  # 只比较工作量
    hints = loops._OwnerWakeHints(_context(tmp_path)[0])
    try:
        hints.note_maintenance_tick(0.1, 0.1)
        step = pack.pack_task_records_slice(env.home, {}, now=time.time() + GRACE + 60)
        # 首片领取目录项，后两片消费同一批名字。
        assert len(step["cursor"]["queue"]) <= pack._TASK_RECORD_PACK_PAGE_ENTRIES and not reads
        for epoch in (1, 2):
            reads.clear()
            step = pack.pack_task_records_slice(env.home, step, now=time.time() + GRACE + 60)
            assert step["pending"] and step["packed"] == pack._TASK_RECORD_PACK_PAGE_RECORDS
            assert len(reads) == 2 * step["packed"]
            marker = dict(maintenance_epoch=epoch, maintenance_partial=True, storage_maintenance=dict(task_record_pack=step))
            assert hints._continuation_due(channel, marker, 100) == pytest.approx(100.3)
        marker["maintenance_epoch"] += 1
        assert hints._continuation_due(channel, marker, 101) is None
    finally:
        hints.close()


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("channel", CHANNELS)
def test_settled_new_monitor_runs_leave_no_loose_task_files(tmp_path, channel, where):
    env = _home(tmp_path, channel, where)
    _activate(env)
    time.sleep(0.01)
    ids = [_run(env, n) for n in range(10)]
    files = _files(env, ids)
    assert len(files) == 30 and all(p.exists() for p in files)
    before = _readers(env, ids)
    originals = {p: p.read_bytes() for p in files if not p.name.endswith(".lock")}
    step = _maintain(env, time.time() + GRACE + 60)
    # 30 个原件（10 条记录、10 把 JSON 锁、10 个历史成员）都不在原处；每个读口答案不变。
    assert [p for p in files if p.exists()] == [], step
    assert _readers(env, ids) == before
    assert _heal(env) == 0
    assert _readers(env, ids) == before
    # 月段里每条记录和成员各一份，逐字节等于原件；每户每流一个本月分片。
    pack = importlib.import_module(PACK)
    found = pack.read_packed_task_files(tuple(originals))
    assert {p: f.data for p, f in found.items()} == originals
    assert len(_rows(env)) == 20 and step.get("activated_ns", 0) > 0
    # 同一拍里 SA-11 的唤醒账（SA-9 的运行目录同理）也进本户月段，各占自己的流；这里只数本单的两条流。
    parts = sorted(p for p in (env.root / "archive" / "segments").rglob("*.jsonl")
                   if p.parent.name in {"task_record", "task_member"})
    assert {p.parent.name for p in parts} == {"task_record", "task_member"} and len(parts) == 2


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("channel", CHANNELS)
def test_only_settled_rounds_pack_with_or_without_mark(tmp_path, channel, where):
    env = _home(tmp_path, channel, where)
    old = [_run(env, n) for n in range(3)]  # 启用前的旧存量，静置还不满 30 天
    for task in old:
        _strip_mark(env, task, days=29)
    time.sleep(0.01)
    _activate(env)
    time.sleep(0.01)
    unmarked = _run(env, 10)  # 回退期间旧版写的记录：同样结算，没有归属标记
    _strip_mark(env, unmarked, days=29)
    interrupted = _run(env, 12, link="interrupted")  # 可续跑，不算结算
    busy = _run(env, 14, scheduler_done=False)  # 链接已完成，调度库还没收尾这次运行
    young = _run(env, 13)
    running = _run(env, 11, settle=False)  # 调度在跑、链接 active（占着线程的后台领取，放最后）
    for task in (running, interrupted, busy):
        _strip_mark(env, task)
    keep = [running, interrupted, busy]
    for task in ("question", old[0] + "-continue-12345678", "srun_manual", "srun_" + "a" * 32):
        env.store.tasks.bind(dict(thread_id=env.thread, task_id=task, goal="和监控同一个问题", status="completed"))
        keep.append(task)
    files = _files(env, keep)
    before = _stat(files)
    old_files, young_files = _files(env, [*old, unmarked]), _files(env, [young])
    old_before, young_before = _stat(old_files), _stat(young_files)
    _maintain(env, time.time() + 60)  # 宽限内：已结算的也不动
    assert (_stat(old_files), _stat(young_files), _stat(files)) == (old_before, young_before, before)
    _maintain(env, time.time() + GRACE + 180)  # 旧版写的近 30 天原样留着，退回旧版照样列得出
    assert (_stat(old_files), _stat(files)) == (old_before, before)
    assert [p for p in young_files if p.exists()] == []
    # 满 30 天才收；手动提问、派生号和未结算的运行一直不碰。
    _maintain(env, time.time() + 2 * 86400)
    assert [p for p in old_files if p.exists()] == [] and _stat(files) == before
    # 带归属、已关闭、静置满宽限却证不了的那一条按原因计数留着（调度还持有这次运行）。
    pack = importlib.import_module(PACK)
    step = pack.pack_task_records_slice(env.home, {}, now=time.time() + 2 * 86400)
    assert step.get("unproven") == {"scheduler_busy": 1}, step


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("channel", CHANNELS)
def test_a_late_stop_after_packing_writes_a_new_loose_revision_that_wins(tmp_path, channel, where):
    env = _home(tmp_path, channel, where)
    _activate(env)
    time.sleep(0.01)
    ids = [_run(env, n) for n in range(3)]
    _maintain(env, time.time() + GRACE + 60)
    record = env.store.storage.task_path(ids[0])
    assert not record.exists()
    packed = env.store.tasks.load(ids[0]).to_dict()
    # 控制面迟到停止（已完成的运行）：照常改成 cancelled，新散件为准；其余字段一个不丢。
    stopped = env.store.tasks.update_status({"task_id": ids[0], "status": "cancelled", "now": time.time()})
    assert stopped.status == "cancelled" and record.exists()
    assert {**packed, "status": "cancelled"} == stopped.to_dict()
    assert env.store.tasks.load(ids[0]).status == "cancelled"
    # 续跑关联和目标修改也落到放回的散件上。
    assert env.store.tasks.append_continuation_ref({"task_id": ids[1], "row": {"message_id": "m-1"}}) is not None
    assert env.store.tasks.update_goal({"task_id": ids[2], "goal": "Count red tiles"}).goal == "Count red tiles"
    assert env.store.tasks.load(ids[1]).continuation_refs == ({"message_id": "m-1"},)
    assert _heal(env) == 0
    after = _readers(env, ids)
    # 宽限后再打包新修订；读者答案不变，最近发表的修订为准。
    _maintain(env, time.time() + 2 * GRACE + 120)
    assert [p for p in _files(env, ids) if p.exists()] == []
    assert _readers(env, ids) == after
    assert env.store.tasks.load(ids[0]).status == "cancelled"
    # 原件和打包件都没有的任务：迟到写入口直接返回 None，不取锁、不留空锁文件。
    ghost = env.store.storage.task_path("never-existed")
    assert env.store.tasks.update_goal({"task_id": "never-existed", "goal": "Count red tiles"}) is None
    assert env.store.tasks.append_continuation_ref({"task_id": "never-existed", "row": {"message_id": "m-2"}}) is None
    assert not os.path.lexists(ghost) and not os.path.lexists(f"{ghost}.lock")


@pytest.mark.parametrize("channel", CHANNELS)
def test_run_workspace_locks_still_retire_after_the_task_record_is_packed(tmp_path, channel):
    from agent_py_agent.agent.gateway_parts.io import try_existing_file_transition_at
    from agent_py_agent.agent.user_space.task_record_pack import pack_task_records_slice

    env = _home(tmp_path, channel)
    _activate(env)
    time.sleep(0.01)
    ids = [_run(env, n, workspace=True) for n in range(3)]
    retired = ("task.yaml", "run_workspace.json")
    assert all(not (env.works[task] / "collab").exists() for task in ids)
    locks = [env.works[task] / (body + ".lock") for task in ids for body in retired]
    assert all(p.exists() for p in locks)
    now = time.time() + GRACE + 60
    # 记录先被打包（打包每拍一页，运行工作区锁的日页每天一次）；之后日页的结算证明读打包件，锁照常退役。
    prior = {}
    for _ in range(10):
        prior = pack_task_records_slice(env.home, prior, now=now, borrow=try_existing_file_transition_at)
        if not prior.get("pending"):
            break
    assert [p for p in _files(env, ids) if p.exists()] == []
    for _ in range(20):
        owner_maintenance.run_owner_retention_if_due(env.home, now=now + 60)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text())
        if marker.get("run_workspace_locks", {}).get("partial") is not True:
            break
    assert [p for p in locks if p.exists()] == []
    # 合入 SA-9 后，已结算的纯骨架运行目录会整目录打包进本户月段：正文要么还在原处，要么能从整目录包读回。
    from agent_py_agent.agent.user_space import read_packed_run_files

    bodies = [env.works[task] / body for task in ids for body in retired]
    gone = [p for p in bodies if not p.exists()]
    assert set(read_packed_run_files(gone)) == set(gone)


class _Killed(BaseException):
    """模拟进程在打包中途被杀：不被任何 except Exception 吞掉。"""


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("stage", ["member_append", "member_published", "member_read", "record_append", "record_published",
                                   "record_read", "member_retired", "record_retired", "lock_retired"])
def test_a_crash_at_each_step_then_a_rerun_packs_each_pair_once(tmp_path, monkeypatch, channel, stage):
    env = _home(tmp_path, channel)
    ids = [_run(env, n) for n in range(3)]
    for task in ids:
        _strip_mark(env, task)
    _activate(env)
    files = _files(env, ids)
    originals = {p: p.read_bytes() for p in files if not p.name.endswith(".lock")}
    before = _readers(env, ids)
    pack = importlib.import_module(PACK)
    target = (pack.SegmentStore, "_publish")
    if stage.endswith("_read"):
        target = (pack.SegmentStore, "read")
    if stage.endswith("_retired"):
        target = (pack, "_retire_record" if stage == "lock_retired" else "unlink_verified_leaf")
    real = getattr(*target)
    calls = []

    def killed(*args, **kwargs):
        calls.append(True)
        if stage.startswith("record_") and len(calls) < 2:
            return real(*args, **kwargs)
        if not stage.endswith("_append"):
            real(*args, **kwargs)
        raise _Killed(stage)

    monkeypatch.setattr(*target, killed)
    with pytest.raises(_Killed):
        _maintain(env, time.time() + GRACE + 60)
    monkeypatch.setattr(*target, real)
    # 中断态下新版读者答案不变，heal 不剔除任何成员。
    assert _readers(env, ids) == before
    assert _heal(env) == 0
    _maintain(env, time.time() + GRACE + 180)
    assert [p for p in files if p.exists()] == []
    assert _readers(env, ids) == before
    found = pack.read_packed_task_files(tuple(originals))
    assert {p: f.data for p, f in found.items()} == originals
    rows = _rows(env)
    assert len(rows) == len({(kind, key) for kind, key, _ in rows}) == 6


@pytest.mark.parametrize("channel", CHANNELS)
def test_old_stock_pass_is_bounded_and_idle_ticks_cost_under_a_millisecond(tmp_path, channel):
    from agent_py_agent.agent.user_space.task_record_pack import pack_task_records_slice

    env = _home(tmp_path, channel)
    old = [_run(env, n) for n in range(24)]
    for task in old:
        _strip_mark(env, task)
    before = _readers(env, old)
    time.sleep(0.01)
    _activate(env)
    now = time.time() + GRACE + 60
    prior, costs, total = {}, [], 0
    while True:
        start = time.perf_counter()
        prior = pack_task_records_slice(env.home, prior, now=now)
        total += prior["packed"]
        costs.append(time.perf_counter() - start)
        if not prior.get("pending"):
            break
        assert len(costs) < 2 * len(old)
    assert total == len(old) and prior.get("activated_ns", 0) > 0
    assert not any(path.exists() for path in _files(env, old)) and _readers(env, old) == before
    idle = []
    for index in range(100):
        start = time.perf_counter()
        pack_task_records_slice(env.home, prior, now=now + index)
        idle.append(time.perf_counter() - start)
    assert statistics.median(idle) < 0.001, statistics.median(idle)
    print(f"old-stock slices={len(costs)} max_ms={max(costs) * 1000:.1f} idle_p50_us={statistics.median(idle) * 1e6:.0f}")


# ---- 回退到 1208 / 1117 再重新升级 ----

_OLD = r"""
import json, sys
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path.cwd().resolve())
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
buf = json.load(sys.stdin)
if buf['kept']:
    from agent_py_agent.agent.user_space import kept_files
    kept_files.declare_writable_process()
home = Path(buf['home'])
ident = OwnerIdentity.local_main() if buf['channel'] == 'local_main' else OwnerIdentity.provider_user('feishu', buf['owner'])
owner = resolve_owner_home(home, ident)
paths = home_paths_with_owner(home_paths(home), owner)
root = Path(paths.owner_home_dir)
assert root == Path(buf['root']), (root, buf['root'])
store = ConversationStore(root / buf['store'])
tasks, thread_id = store.tasks, buf['thread']
out = {}
if buf['action'] == 'read':
    rows = {}
    for task in buf['ids']:
        link, error = tasks.load_report(task)
        rows[task] = {'status': getattr(link, 'status', None), 'error': bool(error),
                      'contains': tasks.contains_task(thread_id, task)}
    links, errors = tasks.list_report(thread_id)
    context, context_errors, warnings, _coverage = tasks.context_report(thread_id)
    thread = store.threads.load_report(thread_id)[0]
    out = {'rows': rows, 'list': sorted(link.task_id for link in links), 'list_errors': len(errors),
           'context': sorted(link.task_id for link in context), 'context_errors': len(context_errors),
           'warnings': sorted(row['id'] for row in warnings),
           'page': sorted(tasks.task_ids_page(thread_id)[0]), 'window': sorted(thread.task_ids)}
elif buf['action'] == 'heal':
    pruned, cursor = 0, None
    for _ in range(64):
        thread = store.threads.load_report(thread_id)[0]
        result = tasks.heal_broken_links(thread, cursor=cursor)
        pruned += result['pruned_task_ids']
        if result['complete']:
            break
        cursor = result['cursor']
    root_h = task_history.history_root(store.storage.thread_path(thread_id))
    out = {'pruned': pruned, 'members': sorted(t for t in buf['ids'] if root_h.joinpath(*task_history._member_parts(t)).exists())}
elif buf['action'] == 'maintain':
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    result = run_owner_retention_if_due(paths, now=buf['now'])
    out['ran'] = bool(result.ran)
elif buf['action'] == 'schedule':
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository
    from agent_py_agent.agent.scheduler.service import SchedulerService
    repo = SchedulerRepository(Path(paths.owner_scheduler_dir), owner_id=paths.owner_id, owner_kind=ident.owner_kind,
                               owner_provider=ident.provider, due_owner_id=ident.owner_id)
    service = SchedulerService(repo, conversation_store=store, monitor_jitter_window_seconds=0, monitor_pool=object())
    wakes = service.enqueue_ready_runs(now=buf['now'])
    runs = [store.wakes.pending_one(wake).root_task_id for wake in wakes]
    out = {'wakes': len(wakes), 'reruns': sorted(set(runs) & set(buf['ids']))}
    if buf.get('advance'):
        signal = store.wakes.pending_one(wakes[0])
        claim = service.claim_wake(signal, now=buf['now'] + 1).claim
        repo.mark_run_running(claim.run_id, claim.claim_id, now=buf['now'] + 2)
        tasks.update_status(dict(task_id=claim.run_id, status='completed', now=buf['now'] + 3))
        done = service.finish(claim, status="done", delivery_status="not_applicable", now=buf['now'] + 4)
        assert done['status'] == 'done' and store.wakes.mark_handled(wakes[0], now=buf['now'] + 5)
        out['next'] = claim.run_id
elif buf['action'] == 'stop':
    late = tasks.update_status({'task_id': buf['ids'][0], 'status': 'cancelled', 'now': buf['now']})
    out = {'late': getattr(late, 'status', None)}
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def releases():
    from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

    if not (Path(__file__).resolve().parents[2] / ".git").exists():
        pytest.skip("1208 源码要从本地 Git 对象库归档；没有源码不算已验证。")
    legacy = os.getenv("MY_AGENT_B2_LEGACY_EXPORT")
    with FrozenReaders() as readers:
        tree, env = readers._tree(R1208)
        sources = {"1208": (tree, env), "20261226.3": readers._tree("1626f8f7b1a8c9c43f34fed8631aae9dfa36d4f8")}
        if legacy:
            old = Path(legacy).resolve(strict=True)
            sources["1117"] = (old, {**env, "PYTHONPATH": str(old)})
        yield sources


def _old(release, env, action, **data):
    tree, base_env = release
    payload = dict(home=str(env.home.root), channel=env.channel, owner=env.owner_id, root=str(env.root),
                   thread=env.thread, store=env.store_rel, action=action, kept=env.kept, **data)
    proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD], cwd=tree, env=base_env,
                          input=json.dumps(payload), capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _toy_env(tmp_path, monkeypatch, channel, where="owner"):
    """与 test_storage_wiring 同一替身安装：真实启用流程升代并发布 K0 见证，真实 export-back --all 交接回旧代。"""
    from agent_py_agent.tests import test_storage_wiring as wiring

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    key = wiring.LOCAL if channel == "local_main" else wiring.USER
    ctx.before = {wiring.LOCAL: wiring.seed(ctx.home, wiring.LOCAL, None)}
    if channel == "feishu":
        ctx.before[key] = wiring.seed(ctx.home, key, "2")
    home = ensure_my_agent_home(ctx.home)
    ident = (OwnerIdentity.local_main() if channel == "local_main"
             else OwnerIdentity.provider_user("feishu", key.rsplit("/", 1)[-1]))
    owner = ensure_owner_home(ctx.home, ident) if channel == "feishu" else resolve_owner_home(ctx.home, ident)
    paths = home_paths_with_owner(home, owner)
    env = SimpleNamespace(channel=channel, main=ctx.home / "owners" / wiring.LOCAL, owner_id=key.rsplit("/", 1)[-1])
    _attach(env, paths, owner, ident, where)
    assert env.root == ctx.home / "owners" / key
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


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name", ["1208", "1117", "20261226.3"])
def test_rollback_hides_packed_runs_without_ghosts_or_reruns_and_reupdate_reads_all(
        tmp_path, monkeypatch, channel, name, releases, where):
    if name not in releases:
        pytest.skip("set MY_AGENT_B2_LEGACY_EXPORT to an exact 1117 Git export")
    release = releases[name]
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel, where)
    env.kept = name == "20261226.3"
    env.store.tasks.bind(dict(thread_id=env.thread, task_id="question", goal="普通提问", status="completed"))
    old = ["question", _run(env, 1)]  # 后一个是旧版近一个月里跑的监控，留原件
    _strip_mark(env, old[1], days=29)
    aged = _run(env, 2)
    _strip_mark(env, aged)
    old_files = _files(env, old)
    old_before = _stat(old_files)
    time.sleep(0.01)
    wiring.finish(ctx)  # 更新：真实启用流程升代、发布见证
    time.sleep(0.01)
    marked = [_run(env, 10 + n) for n in range(2)]
    new = [aged, *marked]
    new_files = _files(env, new)
    originals = {p: p.read_bytes() for p in new_files if not p.name.endswith(".lock")}
    before = _readers(env, [*old, *new])
    _maintain(env, time.time() + GRACE + 60)
    assert [p for p in new_files if p.exists()] == [] and _stat(old_files) == old_before
    # 回退：真实 export-back --all 交接回旧代（替身只代安装与停服），1117 另做离线转换。
    if not env.kept:
        assert wiring.main(["storage", "export-back", "--all"]) == 0
    if name == "1117":
        _convert_for_1117(env)
    ids = [*old, *new]
    restored = [*old, aged]
    seen = _old(release, env, "read", ids=ids)
    assert set(seen["page"]) == set(ids if env.kept else restored) and not seen["list_errors"], seen
    if env.kept:
        assert set(seen["list"]) == set(ids) and all(row["contains"] for row in seen["rows"].values())
        assert _old(release, env, "heal", ids=ids) == {"pruned": 0, "members": old}
        next_run = _old(release, env, "schedule", ids=ids, now=time.time() + 86460, advance=True)
        assert not next_run["reruns"] and env.store.tasks.load(next_run["next"]).status == "completed"
        return
    # 旧记录及导回的升级前监控：旧版照常全读；带本版标记的新调度记录：看不到（None），不报坏账、不抛错。
    assert all(seen["rows"][t] == {"status": "completed", "error": False, "contains": True} for t in restored), seen
    assert all(seen["rows"][t]["status"] is None and not seen["rows"][t]["error"] for t in marked), seen
    assert set(restored) <= set(seen["list"]) and not set(marked) & set(seen["list"]) and not seen["list_errors"], seen
    assert not seen["context_errors"] and set(restored) <= set(seen["context"]), seen
    # 旧版 heal：不剔除任何成员，也不为已打包的成员写 removed 散件。
    healed = _old(release, env, "heal", ids=ids)
    assert healed == {"pruned": 0, "members": sorted(restored)}, healed
    # 旧版 owner 维护与调度入队：不崩、不重跑已打包的运行（下一期的新运行不算重跑）。
    assert _old(release, env, "maintain", now=time.time() + GRACE + 120)["ran"]
    scheduled = _old(release, env, "schedule", ids=ids, now=time.time() + 86460, advance=True)
    assert scheduled["reruns"] == [], scheduled
    # 旧版迟到停止一条已打包的运行：找不到记录，返回空，不建新记录、不抛错。
    assert _old(release, env, "stop", ids=marked, now=time.time())["late"] is None
    assert not env.store.storage.task_path(marked[0]).exists()
    assert _stat(old_files) == old_before
    # 重新升级：新版逐字节读回已打包的记录和成员，读者答案不变。
    wiring.finish(ctx)
    pack = importlib.import_module(PACK)
    found = pack.read_packed_task_files(tuple(originals))
    assert {p: f.data for p, f in found.items()} == originals
    assert _readers(env, ids)["list"][:len(ids)] == before["list"]
    assert _heal(env) == 0
    assert list(env.store.tasks.iter_task_ids(env.thread)) == [*ids, scheduled["next"]]


@pytest.mark.parametrize("channel", CHANNELS)
def test_ten_thousand_old_task_files_page_in_bounded_steps_and_a_new_run_still_packs(tmp_path, monkeypatch, channel):
    """1 万个更新前写的旧任务文件（没有本版归属）：每拍只列有界个名字，续点每拍都前进（一开页就超时也前进），
    新结算的运行在有界拍数内打包；旧件一个不动、一个不进月段。"""
    pack = importlib.import_module(PACK)
    env = _home(tmp_path, channel)
    tasks = env.store.storage.task_path("probe").parent
    tasks.mkdir(parents=True, exist_ok=True)
    old = [tasks / f"old-{n:05}.json" for n in range(10_000)]
    for path in old:
        path.write_text(json.dumps({"task_id": path.stem, "thread_id": "thread-old", "goal": "old",
                                    "status": "completed"}))
    before = {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in old}
    time.sleep(0.01)
    _activate(env)
    time.sleep(0.01)
    new = [_run(env, n) for n in range(2)]
    # 每拍实际列出的名字数：整目录列出排序（_sorted_names）与按物理续点领取（directory_page）都计入。
    listed = [0]
    real_sorted, real_page = pack._sorted_names, getattr(pack, "directory_page", None)

    def sorted_spy(directory):
        names = real_sorted(directory)
        listed[-1] += len(names)
        return names

    monkeypatch.setattr(pack, "_sorted_names", sorted_spy)
    if real_page is not None:
        def page_spy(*args, **kwargs):
            names, following, complete = real_page(*args, **kwargs)
            listed[-1] += len(names)
            return names, following, complete

        monkeypatch.setattr(pack, "directory_page", page_spy)
    page_limit = pack._TASK_RECORD_PACK_PAGE_ENTRIES
    # 只按条数切页，忙机墙钟不改变拍数；超时仍前进另在下面单独核。
    monkeypatch.setattr(pack, "_TASK_RECORD_PACK_PAGE_MS", 60_000)
    now = time.time() + GRACE + 60
    prior, seen = {}, []
    for _ in range(len(old) // (page_limit - 1) + 4):
        listed.append(0)
        prior = pack.pack_task_records_slice(env.home, prior, now=now)
        assert listed[-1] <= page_limit, listed[-1]
        if not prior.get("pending"):
            break
        assert prior.get("cursor") and prior["cursor"] not in seen
        seen.append(prior["cursor"])
    else:
        pytest.fail("one pass over 10,000 old task files did not finish in a bounded number of ticks")
    assert prior.get("packed", 0) + sum(1 for p in _files(env, new) if not p.exists()) > 0
    assert [p for p in _files(env, new) if p.exists()] == []
    assert len(seen) >= len(old) // page_limit
    assert {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in old} == before
    assert not [row for row in _rows(env) if "/old-" in row[1]] and len(_rows(env)) == 4
    # 一开页就超时：每拍仍至少看一个名字，续点照样前进。
    monkeypatch.setattr(pack, "_TASK_RECORD_PACK_PAGE_MS", 0)
    prior = {"activated_ns": prior["activated_ns"]}
    seen = []
    for _ in range(3):
        listed.append(0)
        prior = pack.pack_task_records_slice(env.home, prior, now=now)
        # 续点（物理位置或领到未看的名字）每拍都变：至少看了一个名字；一次最多领一页额度。
        assert prior.get("pending") and prior.get("cursor") and prior["cursor"] not in seen, prior
        assert listed[-1] <= page_limit
        seen.append(prior["cursor"])
    assert listed[-3] >= 1 and len(seen[-1]["queue"]) < len(seen[0]["queue"])



def test_a_cold_resume_charges_replayed_directory_entries_to_the_page_budget(tmp_path, monkeypatch):
    """Dot 555 P1-3：可移植目录流冷续点（别的进程留下、本进程没有流缓存）要先重放已读过的项；重放读过的项也记进本页
    额度，一页实际读的目录项不超过一页额度。续点里 last_scanned 与 visited 不同（上次领取不是整段），不能靠续点相等
    提前收手。"""
    import subprocess
    import sys

    from agent_py_agent.agent.user_space import directory_paging

    pack = importlib.import_module(PACK)
    root = tmp_path / "home"
    tasks = root / "conversations" / "tasks"
    tasks.mkdir(parents=True)
    cap = pack._TASK_RECORD_PACK_PAGE_ENTRIES
    for i in range(2 * cap):
        (tasks / f"tile-{i:05}.txt").touch()
    script = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.common.bounded_walk import directory_page
root, parts, limit = json.load(sys.stdin)
cursor = {}
for _ in range(2):
    names, cursor, done = directory_page(Path(root), tuple(parts), cursor, limit, require_dir_fd=False,
                                         native_directory_supported=lambda: False)
print(json.dumps(cursor))
"""
    repo = Path(__file__).resolve().parents[2]
    child = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", script], cwd=repo,
                           env={**{k: os.environ[k] for k in ("HOME", "MY_AGENT_HOME", "TMPDIR")},
                                "PYTHONPATH": str(repo), "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
                           input=json.dumps([str(root), ["conversations", "tasks"], cap // 2]),
                           capture_output=True, text=True, timeout=60, check=True)
    cursor = json.loads(child.stdout)
    assert cursor["visited"] == cap and cursor["last_scanned"] == cap // 2
    monkeypatch.setattr(directory_paging, "_native_directory_supported", lambda: False)
    scanned, real_page = [0], pack.directory_page

    def watch(*args, **kwargs):
        names, state, eof = real_page(*args, **kwargs)
        scanned[-1] += state.get("last_scanned", 0)
        return names, state, eof

    monkeypatch.setattr(pack, "directory_page", watch)
    position, done = {"dir": cursor, "queue": [], "eof": False}, False
    for _ in range(8):
        page = pack._Page(time.time(), time.monotonic() + 30, time.time_ns())
        position, done = pack._discover(root, None, position, page, frozenset(), frozenset())
        assert scanned[-1] <= cap, f"one page read {scanned[-1]} directory entries; budget {cap}"
        assert not page.pairs
        if done:
            break
        scanned.append(0)
    assert done


def test_a_deferred_directory_read_yields_the_page_without_polling_again(tmp_path, monkeypatch):
    """目录流一项也没读又没到底（流缓存满被推迟）不是走完：本页让出，同一页不再去读，续点原样留到下页。"""
    pack = importlib.import_module(PACK)
    root = tmp_path / "home"
    (root / "conversations" / "tasks").mkdir(parents=True)
    calls = []

    def deferred(*args, **kwargs):
        calls.append(1)
        assert len(calls) == 1, "the same deferred directory page was read again inside one page"
        return [], {"last_scanned": 0}, False

    monkeypatch.setattr(pack, "directory_page", deferred)
    before = {"dir": {"offset": 0, "visited": 7}, "queue": [], "eof": False}
    page = pack._Page(time.time(), time.monotonic() + 30, time.time_ns())
    position, done = pack._discover(root, None, dict(before), page, frozenset(), frozenset())
    assert not done and position["dir"] == before["dir"] and not page.pairs and not page.orphans


# ---- 真实路径：任务链接在工作区会话库 ----

def _real_runs(env, base, count):
    """产品真实路径（同 fr_growth_harness 的 _monitors/_tick_monitors）：SimpleAgent + 离线 Echo 档 + 调度入队 +
    后台主代理执行，投递 none；count 个一次性 at 计划各跑一轮。返回 (代理自己的工作区会话库, 线程, 运行号)。"""
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.conversation.channels import FakeDeliveryService
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation

    ident = env.ident
    config = AgentConfig(model_backend="echo", enable_plugins=False, my_agent_home=str(env.home.root),
                         my_agent_owner_provider=ident.provider, my_agent_owner_kind=ident.owner_kind,
                         my_agent_owner_id=ident.owner_id, enable_self_learning=False, mcp_servers={},
                         memory_curator_enabled=False, memory_compact_remote_enabled=False)
    main = home_paths_with_owner(ensure_my_agent_home(env.home.root),
                                 resolve_owner_home(env.home.root, OwnerIdentity.local_main()))
    profile = "00000000-0000-4000-8000-000000000001"
    host = SimpleNamespace(home_paths=main, config=config)
    execute_model_profile_operation(host, "add", {"profile_id": profile, "profile": {
        "transport": "offline", "model_backend": "echo", "capability": "agentic", "model_name": "fixture-echo"}})
    for operation in ("set_default", "set_initial"):
        execute_model_profile_operation(host, operation, {"profile_id": profile})
    base.mkdir(parents=True, exist_ok=True)
    agent = SimpleAgent(config, base)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.delivery_service = FakeDeliveryService()
    try:
        assert Path(agent.home_paths.owner_home_dir) == env.root
        now = time.time()
        thread = agent.conversation_store.threads.get_or_create({
            "channel": "tui" if env.channel == "local_main" else "feishu", "channel_conversation_id": "monitor",
            "canonical_user_id": ident.owner_id, "channel_user_id": ident.owner_id,
            "owner_id": agent.home_paths.owner_id, "owner_home": str(env.root), "workspace_root": str(base),
            "now": now - 120}).thread_id
        for n in range(count):
            agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
                name=f"synthetic monitor {n}", prompt="Report synthetic status.", thread_id=thread,
                source_thread_id=thread, now=now - 60, delivery={"mode": "none"},
                schedule={"kind": "at", "at": now - 1, "timezone": "UTC"}))
        runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store,
                                             channels=agent.delivery_service)
        scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": runtime.store,
                                                 "scheduler_service": agent.scheduler_service})
        agent.scheduler_service.enqueue_ready_runs(now=now)
        for step in range(6 * count):
            scheduler.tick(now=now + step)
            rows, errors = agent.scheduler_repository.history()
            if len(rows) == count and all(row["status"] == "done" for row in rows):
                break
        assert not errors and [row["status"] for row in rows] == ["done"] * count, [
            (row["status"], row.get("error_code"), str(row.get("error"))[:300]) for row in rows]
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
    return agent.conversation_store, {row["run_id"]: row["thread_id"] for row in rows}


@pytest.mark.parametrize("channel", CHANNELS)
def test_real_monitor_runs_pack_their_workspace_store_files_three_to_zero(tmp_path, channel):
    """主控 12-18 05:5x：两份真实数据 45/57 个运行的任务链接在工作区会话库，户级会话库 0 个；只走户级库的打包一个都
    没收。红（717adb2e5）：真实路径跑 3 轮、过宽限维护后，工作区会话库每轮 3 个散件（记录、JSON 锁、历史成员）原样
    留着。绿：3 → 0，各读口答案不变，heal 不剔除；月段键是相对户根的工作区原路径。"""
    env = _home(tmp_path, channel)
    _activate(env)
    time.sleep(0.01)
    store, runs = _real_runs(env, tmp_path / "base", 3)
    assert not list(store.storage.wake_attempts_dir.glob("*.json.lock"))
    # 每个任务在自己的会话里跑，会话记录和历史成员按那一轮所在的会话取。
    spaces = {run: SimpleNamespace(store=store, thread=thread) for run, thread in runs.items()}
    assert len(set(runs.values())) == 3
    prefix = store.storage.task_path("probe").parent.relative_to(env.root).parts[:4]
    assert prefix[:3] == ("workspace", "runtime", "workspaces") and len(runs) == 3
    for run in runs:
        # 真实路径建的链接带本版打包归属（scheduler/service.py _prepare_task_link），已完成；户级会话库没有它。
        link = json.loads(store.storage.task_path(run).read_text())
        assert link["pack_origin"] == "monitor_run.v1" and link["status"] == "completed", link
        assert env.store.tasks.load(run) is None
    files = [path for run, ws in spaces.items() for path in _files(ws, [run])]
    assert len(files) == 9 and all(p.exists() for p in files)
    originals = {p: p.read_bytes() for p in files if not p.name.endswith(".lock")}
    before = {run: _readers(ws, [run]) for run, ws in spaces.items()}
    step = _maintain(env, time.time() + GRACE + 60)
    assert [p for p in files if p.exists()] == [], step
    assert {run: _readers(ws, [run]) for run, ws in spaces.items()} == before
    assert [_heal(ws) for ws in spaces.values()] == [0, 0, 0]
    assert {run: _readers(ws, [run]) for run, ws in spaces.items()} == before
    pack = importlib.import_module(PACK)
    found = pack.read_packed_task_files(tuple(originals))
    assert {p: f.data for p, f in found.items()} == originals
    rows = _rows(env)
    assert len(rows) == 6 and all(row[1].startswith("/".join(prefix) + "/conversations/") for row in rows), rows


@pytest.mark.parametrize("channel", CHANNELS)
def test_ten_thousand_old_task_files_across_workspace_stores_page_in_bounded_steps(tmp_path, monkeypatch, channel):
    """真实 local/main 有 137 个工作区会话库：1 万个旧件分在 40 个库（每库 250 个），另有 100 个库没有 tasks/。
    一个续点先库名后记录名：每拍列出的名字（库名与记录名合计）不超过一页额度，续点每拍前进，一遍在有界
    拍数内走完；工作区会话库里新结算的运行照样打包，旧件一个不动、一个不进月段。"""
    pack = importlib.import_module(PACK)
    env = _home(tmp_path, channel, "workspace")
    workspaces = env.root / "workspace" / "runtime" / "workspaces"
    old = []
    for n in range(40):
        tasks = workspaces / f"old-{n:03}" / "conversations" / "tasks"
        tasks.mkdir(parents=True)
        for m in range(250):
            path = tasks / f"old-{m:03}.json"
            path.write_text(json.dumps({"task_id": path.stem, "thread_id": "thread-old", "goal": "old",
                                        "status": "completed"}))
            old.append(path)
    for n in range(100):
        (workspaces / f"empty-{n:03}").mkdir()
    scopes = len(list(workspaces.iterdir()))
    before = {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in old}
    time.sleep(0.01)
    _activate(env)
    time.sleep(0.01)
    new = [_run(env, n) for n in range(2)]
    listed, probed = [0], set()
    real_page = pack.directory_page

    def page_spy(root, parts, *args, **kwargs):
        names, following, complete = real_page(root, parts, *args, **kwargs)
        listed[-1] += len(names)
        probed.update(parts[3:4])
        return names, following, complete

    monkeypatch.setattr(pack, "directory_page", page_spy)
    page_limit = pack._TASK_RECORD_PACK_PAGE_ENTRIES
    monkeypatch.setattr(pack, "_TASK_RECORD_PACK_PAGE_MS", 60_000)
    now = time.time() + GRACE + 60
    prior, seen = {}, []
    for _ in range((len(old) + 4 * scopes) // (page_limit - 32) + 4):
        listed.append(0)
        prior = pack.pack_task_records_slice(env.home, prior, now=now)
        assert listed[-1] <= page_limit, listed[-1]
        if not prior.get("pending"):
            break
        assert prior.get("cursor") and prior["cursor"] not in seen
        seen.append(prior["cursor"])
    else:
        pytest.fail("one pass over 10,000 old task files in 140 workspace stores did not finish in bounded ticks")
    assert [p for p in _files(env, new) if p.exists()] == []
    assert {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in old} == before
    assert not [row for row in _rows(env) if "/old-" in row[1]] and len(_rows(env)) == 4
    # 每个工作区会话库（含没有 tasks/ 的）都探查过，且一拍走过多个库，不是一拍一库。
    assert probed == {path.name for path in workspaces.iterdir()} and len(seen) < scopes


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("linked", ["scope", "workspaces"])
def test_an_unopenable_workspace_store_is_kept_counted_and_the_pass_still_ends(tmp_path, channel, linked):
    """换成符号链接的工作区会话库（或整个 workspaces 目录）打不开：证不了可打包，按产品规则留着并按原因计数；一遍照常
    走完、不报错休息、不卡全户；能打开的库照常打包；链接目标一个不动。"""
    env = _home(tmp_path, channel, "workspace" if linked == "scope" else "owner")
    _activate(env)
    time.sleep(0.01)
    ids = [_run(env, n) for n in range(2)]
    outside = tmp_path / "outside"
    (outside / "conversations" / "tasks").mkdir(parents=True)
    (outside / "conversations" / "tasks" / "x.json").write_text("{}")
    workspaces = env.root / "workspace" / "runtime" / "workspaces"
    if linked == "scope":
        (workspaces / "linked").symlink_to(outside, target_is_directory=True)
    else:
        workspaces.parent.mkdir(parents=True, exist_ok=True)
        workspaces.symlink_to(outside, target_is_directory=True)
    # 只走本模块：整户维护里别的打包步各有自己对链接的处理。每页各报本页的数，忙机上一页会在墙钟处收手，按整遍累计。
    pack, now = importlib.import_module(PACK), time.time() + GRACE + 60
    step, packed, unproven = {}, 0, {}
    for _ in range(8):
        step = pack.pack_task_records_slice(env.home, step, now=now)
        packed += step.get("packed", 0)
        for key, count in step.get("unproven", {}).items():
            unproven[key] = unproven.get(key, 0) + count
        if not step.get("pending"):
            break
    assert step.get("pending") is False and "reason" not in step and packed == 2, step
    reason = "store_unopenable" if linked == "scope" else "workspaces_unopenable"
    assert unproven == {f"{reason}:NoFollowPathError": 1}, step
    assert [p for p in _files(env, ids) if p.exists()] == []
    assert (outside / "conversations" / "tasks" / "x.json").read_text() == "{}"


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_a_run_whose_workspace_link_is_already_packed_still_settles_through_the_run_dir_page(
        tmp_path, monkeypatch, channel):
    """主控 12-18 06:0x：任务记录打包先收走工作区会话库里的链接以后，运行目录页（SA-9 的 _RunTaskLinks）仍要认出
    这条链接、结算这一轮。认打包件的接口是 read_packed_task_files(path)：工作区链接路径与户级一样解析，逐字节读回。
    这一步要 SA-9 把 _RunTaskLinks 的 lstat 探查改成也认打包件；改之前本用例红（运行留着：task_unverified）。"""
    from datetime import timedelta

    from agent_py_agent.tests import test_fr_monitor_run_link_settle as settle
    from agent_py_agent.tests import test_fr_monitor_run_pack as runs

    ctx, env, wiring = runs._toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    ((_job, run, root),), conversations = settle._real_runs(env, tmp_path / "base", 1)
    # 留存回收工具输出后真实运行留下的两层空目录：纯骨架，结算后整目录打包。
    (root / "work" / "blobs" / "tool_outputs").mkdir(mode=0o700, parents=True)
    os.chmod(root / "work" / "blobs", 0o700)
    link = conversations / "tasks" / f"{run}.json"
    raw = link.read_bytes()
    # 先只走任务记录打包：链接、它的 JSON 锁和历史成员进本户月段；运行目录还没人动。
    pack = importlib.import_module(PACK)
    later = (runs.NOW + timedelta(days=1)).timestamp()
    prior, packed = {}, 0
    for _ in range(8):
        prior = pack.pack_task_records_slice(env.home, prior, now=later)
        packed += prior.get("packed", 0)  # 每页各报本页的数；忙机上一页可能在 40 ms 墙钟处收手，按整遍累计
        if not prior.get("pending"):
            break
    assert packed == 1 and not link.exists() and root.exists(), prior
    found = pack.read_packed_task_files((link,))
    assert set(found) == {link} and found[link].data == raw
    # 运行目录页凭打包件结算这一轮：整目录打包，不留 task_unverified。
    receipt = runs._maintain(env, now=runs.NOW + timedelta(days=1))
    assert receipt["packed_runs"] == 1 and not root.exists(), receipt
