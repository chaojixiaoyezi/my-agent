"""主人 12-18 01:1x：监控要在这一版做好。本版新建的监控运行结算一小时后，运行目录（runs/<日>/<键>/）不留散件。

两种渠道（local/main 与合成飞书户）走同一真实写者（任务链接、认领、运行工作区、收尾）、K0 见证、升代门和 owner
维护入口；不读宿主 home，不启动服务。
红（628096103）：10 个已结算的新运行经维护后，每个运行目录还有 10 个文件（8 份正文 + 2 把共享锁）。
绿：整目录进本户月段，原处 0 个文件；每个读者答案与打包前相同。旧版建的、年轻的、未结算的、在跑的、有子代理的
运行原样留着。回退用真实 1208（本地 Git 归档 155d6e71a）与真实 1117（MY_AGENT_B2_LEGACY_EXPORT 指向的
3db9d1300 导出），在独立子进程里跑它们的 owner 维护、调度、/status 与监控结果读取。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import owner_maintenance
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
NOW = datetime.now(UTC) + timedelta(hours=2)
CHANNELS = ("local", "feishu")
FEISHU = "ou_run_pack_fixture"
MARK = "run_pack_origin"
R1208 = "155d6e71a514093a82a6c9c988487b53176a606f"


def _seed(root):
    with RuntimeRepository(root / "runtime.db").transaction() as conn:
        conn.execute("INSERT INTO metadata VALUES('schema_generation','1')")


def _activate(env):
    """这一版在本户启用：升代，并由首个域导入发布 K0 见证（同 SA-5 的夹具）。"""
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


def _store(paths, channel, identity):
    store = ConversationStore(Path(paths.owner_home_dir) / "conversations")
    thread = store.threads.get_or_create({
        "owner_id": paths.owner_id, "owner_home": str(paths.owner_home_dir), "now": time.time(),
        "canonical_user_id": identity.owner_id, "channel": "tui" if channel == "local" else "feishu",
        "channel_conversation_id": "monitor", "channel_user_id": identity.owner_id,
    })
    return store, thread.thread_id


@pytest.fixture(params=CHANNELS)
def env(tmp_path, request):
    base = ensure_my_agent_home(tmp_path.resolve() / "store")
    main = Path(base.owner_home_dir)
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", FEISHU))
    paths = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    root = Path(paths.owner_home_dir)
    for owner in {main, root}:
        _seed(owner)
    store, thread = _store(paths, request.param, identity)
    made = SimpleNamespace(home=paths, root=root, main=main, channel=request.param, store=store, thread=thread,
                           identity=identity)
    _activate(made)
    return made


def _run(o, n, *, status="DONE", link="completed", finish=True, created_at=None):
    """一轮定时运行走原写者：任务链接、认领、运行工作区、收尾（同 test_fr_monitor_run_files）。"""
    task = f"srun_{n:032x}"
    with o.store.tasks.transition_guard(task):
        assert o.store.tasks.bind({"thread_id": o.thread, "task_id": task, "goal": "Count blue tiles",
                                   "now": time.time()}).status == "active"
    claim = o.store.claims.acquire({"thread_id": o.thread, "task_id": task, "reason": "scheduled_job_due",
                                    "now": time.time()})
    assert claim and claim["status"] == "running"
    key = hashlib.sha256(task.encode()).hexdigest()[:24]
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=Path(o.home.owner_home_dir), template=f"runs/{{date}}/{key}", task_name="count-blue-tiles",
        user_prompt="Count blue tiles", request_id=task, run_id=task, task_id=task, owner_id=o.home.owner_id,
        owner_home=str(o.home.owner_home_dir), source="background_main_agent", created_at=created_at))
    if finish:
        assert finish_run_workspace(FinishRunWorkspaceRequest(root=paths.root, request_id=task, run_id=task,
                                                              task_id=task, status=status)) is not None
        with o.store.tasks.transition_guard(task):
            assert o.store.tasks.update_status({"task_id": task, "status": link, "now": time.time()}).status == link
        assert o.store.claims.finish({"thread_id": o.thread, "claim_id": claim["claim_id"], "status": "finished",
                                      "now": time.time()})["status"] == "finished"
    return task, paths.root


def _unmark(root):
    """更新前（或回退期间）旧版建的运行：同样的骨架，只是身份文件里没有本版归属标记（旧版不写它）。"""
    path = root / "work" / "run_workspace.json"
    payload = json.loads(path.read_text())
    assert payload.pop(MARK) == "new_run.v1"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _files(root):
    """运行目录里的全部普通文件（含锁）。"""
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def _bodies(root):
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode & 0o777)
            for p in _files(root) if not p.name.endswith(".lock")}


def _maintain(env, *, now=NOW, ticks=64):
    """公开 owner 维护入口，接着它自己的续作拍，直到运行页做完。"""
    total = {"packed_runs": 0, "packed_files": 0, "retired": 0}
    kept = {}
    for _ in range(ticks):
        assert owner_maintenance.run_owner_retention_if_due(env.home, now=now.timestamp()).ran
        marker = json.loads((Path(env.home.owner_home_dir) / "data" / "maintenance.json").read_text())
        receipt = marker.get("run_workspace_locks", {})
        for key in total:
            total[key] += receipt.get(key, 0)
        for key, value in receipt.get("kept", {}).items():
            kept[key] = kept.get(key, 0) + value
        if receipt.get("partial") is not True:
            return {**total, "kept": kept}
    pytest.fail("bounded run page did not finish")


def _page(env, *, now=NOW):
    """同一页直接调用（真实端口），直到做完。"""
    cursor, total = None, {"packed_runs": 0, "packed_files": 0, "retired": 0}
    for _ in range(64):
        receipt = owner_maintenance._run_workspace_lock_page(
            env.home, SimpleNamespace(legal_hold=False, load_errors=()), now.timestamp(), cursor, {})
        for key in total:
            total[key] += receipt.get(key, 0)
        if not receipt["partial"]:
            return total
        cursor = receipt["cursor"]
    pytest.fail("bounded run page did not finish")


def _readers(env, runs):
    """SA-6 §5 列出的读者（/status 与 runs 列表、留存运行身份、TUI 续作、任务定位、索引重建、子代理树）。"""
    from agent_py_agent.agent.conversation.task_locator import validate_task_location
    from agent_py_agent.agent.memory_store.retention_scan import _derived_owner_pin_ids
    from agent_py_agent.agent.subagents.kernel import SubagentKernel, SubagentKernelQuery
    from agent_py_agent.agent.subagents.manager import SubAgentManager
    from agent_py_agent.agent.user_space.home_index_rebuild import (
        _task_refs_for_owner,
        _task_state_reports_for_owner,
    )
    from agent_py_agent.agent.user_space.home_runtime_query import (
        TaskWorkspaceQuery,
        find_task_workspace,
        home_runtime_status,
        home_task_workspace_payload,
        list_task_workspaces,
    )
    from agent_py_agent.cli.resume_loop import _load_task_facts

    def payload(task):
        found = home_task_workspace_payload(env.home, task)
        # 模型文件工具读不到已打包的运行（主人 12-18 允许）：推荐读取清单只列散件，不纳入比较。
        return {key: value for key, value in (found or {}).items()
                if key not in ("recommended_read_paths", "authority_validation")}

    owner = resolve_owner_home(env.home.root, env.identity)
    pins = SimpleNamespace(ids=set(), paths=[root for _, root in runs])
    kernel = SubagentKernel(SubAgentManager(env.root / "workspace" / "subagents"))
    answers = {
        "list": list_task_workspaces(env.home, TaskWorkspaceQuery(limit=0)),
        "status": home_runtime_status(env.home),
        "pins": sorted(_derived_owner_pin_ids(env.home, pins)),
        "rebuild": [(ref.task_id, str(ref.task_path), ref.status, ref.title)
                    for ref in _task_refs_for_owner(owner, _task_state_reports_for_owner(owner))],
    }
    for task, root in runs:
        answers[task] = (
            find_task_workspace(env.home, task),
            payload(task),
            _load_task_facts(SimpleNamespace(home_paths=env.home), str(root)),
            validate_task_location(env.home, str(root), task),
            [str(error.get("error_type") or error.get("message") or "")[:80] for error in
             kernel.snapshot(SubagentKernelQuery(scope="task_workspace", task_workspace_dir=str(root))).load_errors],
        )
    return answers


def _segment_rows(env):
    with state._owner(env.root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._file_row_snapshot(owner, ticket) as db:
            return db.execute("SELECT id, revision FROM segment_lookup WHERE kind='run_workspace'").fetchall()


def test_settled_new_runs_leave_no_loose_files_and_every_reader_answers_the_same(env):
    runs = [_run(env, n) for n in range(10)]
    before = {root: _bodies(root) for _, root in runs}
    assert all(len(_files(root)) == 16 for _, root in runs)  # 8 份正文 + 8 把锁
    answers = _readers(env, runs)
    receipt = _maintain(env)
    # 每个运行目录原处 0 个文件（628096103 上每个还剩 8 份正文 + 2 把共享锁）；回收站暂存也清空。
    assert [p.relative_to(root).as_posix() for _, root in runs for p in _files(root)] == []
    assert receipt["packed_runs"] == 10 and not any(root.exists() for _, root in runs), receipt
    assert all(json.loads(data)[MARK] == "new_run.v1" for root, bodies in before.items()
               for rel, (data, _, _) in bodies.items() if rel == "work/run_workspace.json")
    assert _files(env.root / "trash" / "run_pack") == []
    assert _readers(env, runs) == answers
    # 逐字节读回：原字节、权限、mtime 都在包里。
    from agent_py_agent.agent.user_space.run_dir_pack import read_packed_run_files

    for root, bodies in before.items():
        packed = read_packed_run_files([root / rel for rel in bodies])
        assert {path.relative_to(root).as_posix(): data for path, data in packed.items()} == {
            rel: data for rel, (data, _, _) in bodies.items()}
    # 再维护一次：没有可做的，什么都不变。
    rows = _segment_rows(env)
    assert len(rows) == len({key for key, _ in rows}) == 10 * 9  # 每运行 8 份正文 + 1 份整目录清单
    assert _page(env)["packed_runs"] == 0 and _segment_rows(env) == rows


def test_old_young_open_held_and_child_runs_stay_as_they_are(env):
    old = _run(env, 1)
    _unmark(old[1])
    young = _run(env, 2)
    resumable = _run(env, 3, link="interrupted")
    blocked = _run(env, 4, status="BLOCKED")
    guided = _run(env, 5)
    env.store.guidance.append({"target_type": "task", "target_id": guided[0], "message": "Synthetic follow-up"})
    scheduled = _run(env, 6)
    store_json = Path(env.home.owner_home_dir) / "data" / "scheduler" / "store.json"
    store_json.parent.mkdir(parents=True, exist_ok=True)
    store_json.write_text(json.dumps({"schema_version": "scheduler_store.v1", "owner": {}, "updated_at": 0,
                                      "runs": {}, "jobs": {"job_x": {"cancel_pending_run_ids": [scheduled[0]]}}}))
    parent = _run(env, 7, status="CANCELLED", link="cancelled")
    state_path = parent[1] / "work" / "state.json"
    payload = json.loads(state_path.read_text())
    payload["child_run_ids"] = ["child_run_0001"]
    state_path.write_text(json.dumps(payload))
    extra = _run(env, 8)
    (extra[1] / "output" / "report.md").write_text("synthetic report\n")
    open_run = _run(env, 10, finish=False)
    stays = (old, resumable, blocked, guided, scheduled, parent, extra, open_run)
    bodies = {root: _bodies(root) for _, root in (young, *stays)}
    # 年轻：真实时钟，还在宽限内。
    assert _page(env, now=datetime.now(UTC))["packed_runs"] == 0
    assert _bodies(young[1]) == bodies[young[1]]
    receipt = _maintain(env)
    # 只有年轻的那个（宽限后）打包；其余正文逐字节不动。
    assert receipt["packed_runs"] == 1 and not young[1].exists(), receipt
    for _, root in stays:
        assert _bodies(root) == bodies[root], root
    assert {"guidance_pending", "scheduler_pending", "task_open", "run_open"} <= set(receipt["kept"]), receipt


def test_a_legal_hold_keeps_every_run_loose(env):
    runs = [_run(env, n) for n in range(11, 14)]
    bodies = {root: _bodies(root) for _, root in runs}
    policy_path = Path(env.home.owner_retention_json)
    policy = json.loads(policy_path.read_text())
    policy["legal_hold_task_ids"] = [runs[0][0]]
    policy_path.write_text(json.dumps(policy))
    receipt = _maintain(env)
    assert receipt["packed_runs"] == 0 and receipt["kept"] == {"policy_unverified": 1}, receipt
    assert {root: _bodies(root) for _, root in runs} == bodies


class _Crash(BaseException):
    """进程在这一步死掉：页内任何处理都接不住，已持的描述符与锁随退出释放。"""


@pytest.mark.parametrize("step", ["member", "unit", "rename"])
def test_a_crash_at_each_step_is_finished_by_the_next_pass(env, monkeypatch, step):
    from agent_py_agent.agent.user_space import run_dir_pack

    runs = [_run(env, n) for n in range(20, 23)]
    answers = _readers(env, runs)
    calls = []
    if step in ("member", "unit"):
        original = run_dir_pack.RunPackSession.put

        def crash(self, key, revision, data):
            original(self, key, revision, data)
            calls.append(key)
            # 追加第 3 份正文 / 第一份整目录清单之后进程死掉。
            if (step == "member" and len(calls) == 3) or (step == "unit" and key.startswith("units/")):
                raise _Crash

        monkeypatch.setattr(run_dir_pack.RunPackSession, "put", crash)
    else:
        def crash(*args):
            raise _Crash  # rename 之后、删除之前死掉

        monkeypatch.setattr(run_dir_pack, "_remove_tree", crash)
    with pytest.raises(_Crash):
        _page(env)
    monkeypatch.undo()
    # 死掉的那个（页按键序走，不一定是 runs[0]）：rename 前死，整目录在原处；rename 后死，原处整目录已不在，
    # 残件只在回收站里。其余运行还没轮到：整目录原样。原处从不出现缺 state.json 的 work/。
    gone = [root for _, root in runs if not root.exists()]
    assert all((root / "work" / "state.json").is_file() for _, root in runs if root not in gone)
    if step == "rename":
        assert len(gone) == 1 and _files(env.root / "trash" / "run_pack")
    else:
        assert gone == []
    assert _readers(env, runs) == answers
    _maintain(env)
    assert [p for _, root in runs for p in _files(root)] == []
    assert _files(env.root / "trash" / "run_pack") == []
    assert _readers(env, runs) == answers
    rows = _segment_rows(env)
    assert len(rows) == len({key for key, _ in rows}) == 3 * 9


def test_reactivating_a_packed_run_puts_it_back_first(env):
    task, root = _run(env, 30)
    timeline = (root / "work" / "timeline.jsonl").read_bytes()
    day = root.parent.name
    _maintain(env)
    assert not root.exists()
    again = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=Path(env.home.owner_home_dir), template=f"runs/{{date}}/{root.name}", task_name="count-blue-tiles",
        user_prompt="Count blue tiles", request_id=task, run_id=task, task_id=task, owner_id=env.home.owner_id,
        owner_home=str(env.home.owner_home_dir), source="background_main_agent", created_at=f"{day}T12:00:00+00:00"))
    assert again.root == root
    assert (root / "work" / "timeline.jsonl").read_bytes().startswith(timeline)
    assert json.loads((root / "work" / "run_workspace.json").read_text())[MARK] == "new_run.v1"


def test_a_crash_while_putting_a_run_back_leaves_nothing_in_place(env, monkeypatch):
    """放回时整棵树先在回收站搭好再一次 rename：死在 rename 前，原处仍是空的；下次激活整目录放回，暂存过后清掉。"""
    from agent_py_agent.agent.user_space import run_dir_pack

    task, root = _run(env, 32)
    before = _bodies(root)
    day = root.parent.name
    _maintain(env)
    assert not root.exists()
    request = EnsureRunWorkspaceRequest(
        home=Path(env.home.owner_home_dir), template=f"runs/{{date}}/{root.name}", task_name="count-blue-tiles",
        user_prompt="Count blue tiles", request_id=task, run_id=task, task_id=task, owner_id=env.home.owner_id,
        owner_home=str(env.home.owner_home_dir), source="background_main_agent", created_at=f"{day}T12:00:00+00:00")
    original = run_dir_pack._write_tree

    def crash(*args):
        original(*args)
        raise _Crash  # 整棵树已在回收站搭好，rename 回原处之前进程死掉

    monkeypatch.setattr(run_dir_pack, "_write_tree", crash)
    with pytest.raises(_Crash):
        ensure_run_workspace(request)
    monkeypatch.undo()
    trash = env.root / "trash" / "run_pack"
    assert not root.exists() and _files(trash)
    assert ensure_run_workspace(request).root == root
    after = _bodies(root)
    assert set(after) == set(before)
    for rel in ("work/timeline.jsonl", "work/collab/messages.jsonl", "work/collab/findings.jsonl",
                "work/collab/blackboard.md", "work/refs/artifacts/manifest.json"):
        assert after[rel][0].startswith(before[rel][0]), rel
    # 放回用的暂存一小时内不当残件（可能还在搭）；过后运行页清掉。
    _page(env, now=datetime.now(UTC))
    assert _files(trash)
    _page(env, now=datetime.now(UTC) + timedelta(hours=2))
    assert _files(trash) == []


def test_a_busy_owner_state_does_not_stop_a_new_run(env, monkeypatch):
    """本户已有打包运行后，每个新运行激活都要先查有没有它的包；只读快照一时忙（不等的读会失败）也不能让新运行
    起不来：放回这一步等快照，不像读者那样立即报不可读。"""
    from agent_py_agent.agent.user_space import owner_state

    _run(env, 33)
    assert _maintain(env)["packed_runs"] == 1
    original = owner_state._file_row_snapshot

    def busy(owner, ticket, *, blocking=True):
        if not blocking:
            raise BlockingIOError("owner_state snapshot busy")
        return original(owner, ticket, blocking=blocking)

    monkeypatch.setattr(owner_state, "_file_row_snapshot", busy)
    task, root = _run(env, 34)
    assert json.loads((root / "work" / "state.json").read_text())["task_id"] == task


def test_an_idle_pass_adds_well_under_a_millisecond(env, monkeypatch):
    """100 拍空闲页（10 个已打包运行）：打包让一页多花的线程 CPU 中位数不到 1 毫秒。"""
    from agent_py_agent.agent.user_space import run_workspace_locks

    for n in range(40, 50):
        _run(env, n)
    assert _maintain(env)["packed_runs"] == 10

    def p50():
        samples = []
        for _ in range(100):
            start = time.thread_time()
            _page(env)
            samples.append((time.thread_time() - start) * 1000)
        return sorted(samples)[50]

    with_pack = p50()
    monkeypatch.setattr(run_workspace_locks, "_packer", lambda *args: None)
    without = p50()
    assert with_pack - without < 1, (with_pack, without)


# ---- 回退到 1208 / 1117 再重新升级 ----

_OLD = r"""
import json, sys, time
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve().is_relative_to(Path.cwd().resolve())
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
buf = json.load(sys.stdin)
home = Path(buf['home'])
ident = OwnerIdentity.local_main() if buf['channel'] == 'local' else OwnerIdentity.provider_user('feishu', buf['owner'])
owner = resolve_owner_home(home, ident)
paths = home_paths_with_owner(home_paths(home), owner)
assert Path(paths.owner_home_dir) == Path(buf['root']), (paths.owner_home_dir, buf['root'])
out = {}
if buf['action'] == 'write':
    from agent_py_agent.agent.user_space import run_workspace as rw
    task = buf['task']
    made = rw.ensure_run_workspace(rw.EnsureRunWorkspaceRequest(
        home=Path(paths.owner_home_dir), template='runs/{date}/' + buf['key'], task_name='old-release-run',
        user_prompt='Count blue tiles', request_id=task, run_id=task, task_id=task, owner_id=paths.owner_id,
        owner_home=str(paths.owner_home_dir), source='background_main_agent'))
    assert rw.finish_run_workspace(rw.FinishRunWorkspaceRequest(root=made.root, request_id=task, run_id=task,
                                                                task_id=task, status='DONE')) is not None
    out['root'] = str(made.root)
elif buf['action'] == 'probe':
    from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository
    from agent_py_agent.agent.user_space.home_runtime_query import TaskWorkspaceQuery, list_task_workspaces
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    receipts = GatewayReplyDeliveryStore(owner.data_dir / 'channel-delivery')
    out['pending_before'] = len(receipts.pending())
    maintained = run_owner_retention_if_due(paths, now=buf['now'])
    out['maintenance'] = [maintained.ran, maintained.status]
    # 产品（各版 core.py）用 home_paths 的户身份开调度库；仓库直写的夹具（_schedule）用 OwnerIdentity 的字段。
    who = ((paths.owner_provider or 'local', paths.owner_kind or 'main', paths.owner_id or 'local/main')
           if buf.get('product_scheduler') else (ident.provider, ident.owner_kind, ident.owner_id))
    sched = SchedulerRepository(owner.scheduler_dir, owner_provider=who[0], owner_kind=who[1], owner_id=who[2],
                                default_timezone='UTC')
    out['reserved'] = len(sched.reserve_due_runs(now=10**10))
    waiting, errors = sched.waiting_runs()
    out['waiting'] = [len(waiting), len(errors)]
    out['active'] = sched.get_active_run(buf['run']) is not None
    jobs, errors = sched.list_jobs()
    out['jobs'] = [[j['job_id'], j['run_count']] for j in jobs] + [len(errors)]
    for _ in range(20):
        if sched.maintain_history_index().get('complete'):
            break
    history, errors = sched.history(limit=30)
    out['history'] = sorted([r['run_id'], r['status']] for r in history) + [len(errors)]
    items = list_task_workspaces(paths, TaskWorkspaceQuery(limit=0))
    out['status'] = sorted([Path(i['root']).name, i['state'].get('status'), bool(i['state_load_error'])] for i in items)
    out['pending_after'] = len(receipts.pending())
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def releases():
    from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

    if not (Path(__file__).resolve().parents[2] / ".git").exists():
        pytest.skip("1208 源码要从本地 Git 对象库归档；没有源码不算已验证。")
    legacy = os.getenv("MY_AGENT_B2_LEGACY_EXPORT")
    if not legacy:
        pytest.skip("set MY_AGENT_B2_LEGACY_EXPORT to an exact 1117 Git export")
    with FrozenReaders() as readers:
        tree, run_env = readers._tree(R1208)
        old = Path(legacy).resolve(strict=True)
        assert (old / "agent_py_agent/agent/user_space/run_workspace.py").is_file()
        yield {"1208": (tree, run_env), "1117": (old, {**run_env, "PYTHONPATH": str(old)})}


def _old(release, env, action, **data):
    tree, base_env = release
    payload = dict(home=str(env.home.root), channel=env.channel, owner=env.owner_id, root=str(env.root),
                   action=action, **data)
    proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD], cwd=tree, env=base_env,
                          input=json.dumps(payload), capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _toy_env(tmp_path, monkeypatch, channel):
    """与 test_fr_pack_new_turns_only 同一替身安装：真实启用流程升代并发布 K0 见证，真实 export-back --all 回旧代。"""
    from agent_py_agent.tests import test_storage_wiring as wiring

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    key = wiring.LOCAL if channel == "local" else wiring.USER
    ctx.before = {wiring.LOCAL: wiring.seed(ctx.home, wiring.LOCAL, None)}
    if channel == "feishu":
        ctx.before[key] = wiring.seed(ctx.home, key, "2")
    home = ensure_my_agent_home(ctx.home)
    identity = (OwnerIdentity.local_main() if channel == "local"
                else OwnerIdentity.provider_user("feishu", key.rsplit("/", 1)[-1]))
    owner = ensure_owner_home(ctx.home, identity) if channel == "feishu" else resolve_owner_home(ctx.home, identity)
    paths = home_paths_with_owner(home, owner)
    root = Path(paths.owner_home_dir)
    assert root == ctx.home / "owners" / key
    store, thread = _store(paths, channel, identity)
    made = SimpleNamespace(home=paths, root=root, main=ctx.home / "owners" / wiring.LOCAL, channel=channel,
                           store=store, thread=thread, identity=identity, owner_id=key.rsplit("/", 1)[-1])
    return ctx, made, wiring


def _convert_for_1117(env):
    """1117 另需新版离线转换（发行指南 (a)/1117 第 3 步）。"""
    from agent_py_agent.cli.prepare_runtime_db_rollback import main

    for root in sorted({env.main, env.root}):
        for apply in (False, True):
            out = StringIO()
            with redirect_stdout(out):
                code = main(["--owner-home", str(root), "--skip-gateway", *(["--apply"] if apply else [])])
            receipt = json.loads(out.getvalue())
            assert code == 0 and receipt["state"] in ("preview", "ready"), receipt


def _schedule(env):
    """一个监控任务与它已完成的一轮（只走仓库的预约、认领与记账）。"""
    from agent_py_agent.agent.scheduler.repository import (
        SchedulerJobCreateRequest,
        SchedulerRepository,
        SchedulerRunFinish,
    )

    owner = resolve_owner_home(env.home.root, env.identity)
    repo = SchedulerRepository(owner.scheduler_dir, owner_provider=env.identity.provider,
                               owner_kind=env.identity.owner_kind, owner_id=env.identity.owner_id,
                               default_timezone="UTC")
    due = 1000
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="fixture-monitor", prompt="fixture record only", thread_id=env.thread, source_task_id="fixture-monitor",
        skill_refs=[], schedule={"kind": "at", "at": due, "timezone": "UTC"}, delivery={"mode": "none"},
        now=due - 30))
    rows = repo.reserve_due_runs(now=due)
    assert len(rows) == 1
    rid = rows[0]["run_id"]
    claim = repo.claim_run(rid, lease_seconds=30, now=due + 1)
    repo.mark_run_running(rid, claim["claim_id"], now=due + 2)
    repo.finish_run(rid, claim["claim_id"], SchedulerRunFinish(status="done", now=due + 3))
    return job["job_id"], rid


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name", ["1208", "1117"])
def test_rollback_keeps_old_runs_visible_and_reupdate_reads_everything(tmp_path, monkeypatch, channel, name,
                                                                       releases):
    release = releases[name]
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    # 更新前：旧版自己建的两轮运行（真实旧写者）。
    old_roots = [Path(_old(release, env, "write", task=f"old_task_{i}", key=f"old{i:021d}")["root"])
                 for i in range(2)]
    old_before = {root: _bodies(root) for root in old_roots}
    # 更新：真实启用流程升代、发布见证；之后的新运行结算后整目录打包。
    wiring.finish(ctx)
    job, run = _schedule(env)
    new = [_run(env, 60 + n) for n in range(3)]
    new_answers = _readers(env, new)
    receipt = _maintain(env)
    assert receipt["packed_runs"] == 3 and not any(root.exists() for _, root in new), receipt
    assert {root: _bodies(root) for root in old_roots} == old_before
    # 回退：真实 export-back --all 交接回旧代；1117 另做离线转换。
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    if name == "1117":
        _convert_for_1117(env)
    seen = _old(release, env, "probe", now=(NOW + timedelta(days=3)).timestamp(), run=run)
    # 旧版：维护跑完，不卡；调度不重跑（没有新预约、没有等待或活跃的一轮）；不重发（投递待发为 0）；
    # 监控结果照旧读到；/status 列出全部旧运行，已打包的新运行看不到（主人 12-17 允许）。
    assert seen["maintenance"][0] is True and seen["maintenance"][1] in ("success", "partial"), seen
    assert seen["reserved"] == 0 and seen["waiting"] == [0, 0] and seen["active"] is False, seen
    assert seen["pending_before"] == seen["pending_after"] == 0, seen
    assert seen["jobs"] == [[job, 1], 0] and [run, "done"] in seen["history"] and seen["history"][-1] == 0, seen
    assert seen["status"] == sorted([root.name, "DONE", False] for root in old_roots), seen
    assert {root: _bodies(root) for root in old_roots} == old_before
    assert not any(root.exists() for _, root in new)
    # 重新升级：同一启用流程再升代；新版读回全部，新运行来自月段，旧运行照旧是散件且永不打包。
    wiring.finish(ctx)
    assert _readers(env, new) == new_answers
    _maintain(env, now=NOW + timedelta(days=1))
    assert {root: _bodies(root) for root in old_roots} == old_before
    assert _readers(env, new) == new_answers


def _real_monitor_run(env, base):
    """产品真实路径跑一轮监控：SimpleAgent + 离线 Echo 档 + 调度入队 + 后台主代理执行，投递 none
    （同 fr_growth_harness 的 _monitors/_tick_monitors，一次性 at 计划：回退探针预约到远期也不会再到期）。"""
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
    )
    from agent_py_agent.agent.conversation.channels import FakeDeliveryService
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation

    ident = env.identity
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
    before = {run for day in (env.root / "runs").glob("*") for run in day.glob("*")}
    agent = SimpleAgent(config, base)
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.delivery_service = FakeDeliveryService()
    try:
        assert Path(agent.home_paths.owner_home_dir) == env.root
        now = time.time()
        # 代理自己的会话库（工作区内），与 _store 的户级会话库不是同一处。
        thread = agent.conversation_store.threads.get_or_create({
            "channel": "tui" if env.channel == "local" else "feishu", "channel_conversation_id": "monitor",
            "canonical_user_id": ident.owner_id, "channel_user_id": ident.owner_id,
            "owner_id": agent.home_paths.owner_id, "owner_home": str(env.root), "workspace_root": str(base),
            "now": now - 120}).thread_id
        job = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
            name="synthetic monitor", prompt="Report synthetic status.", thread_id=thread, source_thread_id=thread,
            now=now - 60, schedule={"kind": "at", "at": now - 1, "timezone": "UTC"}, delivery={"mode": "none"}))[0]
        runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=agent.delivery_service)
        scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": runtime.store,
                                                 "scheduler_service": agent.scheduler_service})
        agent.scheduler_service.enqueue_ready_runs(now=now)
        for step in range(6):
            scheduler.tick(now=now + step)
        rows, errors = agent.scheduler_repository.history()
        assert not errors and [row["status"] for row in rows] == ["done"], [
            (row["status"], row.get("error_code"), str(row.get("error"))[:300]) for row in rows]
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
    root, = {run for day in (env.root / "runs").glob("*") for run in day.glob("*")} - before
    task = json.loads((root / "work" / "state.json").read_text())["task_id"]
    return job["job_id"], rows[0]["run_id"], task, root


def _layout(root):
    """目录（含空目录）与权限，正文的字节、mtime、权限；锁是写者按需重建的空侧件，不算。"""
    dirs = {p.relative_to(root).as_posix(): p.stat().st_mode & 0o777 for p in root.rglob("*") if p.is_dir()}
    return dirs, _bodies(root)


def _settle_like_the_closeout_writers(env, root):
    """按规范收尾写者结算真实路径留下的一轮（同 _run 的收尾）：state.json 经 finish_run_workspace 写终态，户级会话库的
    任务链接关闭。真实路径今天两样都不做（调用方先断言），这是 SA-9 报告里另列的阻塞。"""
    identity = json.loads((root / "work" / "run_workspace.json").read_text())
    task = identity["task_id"]
    assert finish_run_workspace(FinishRunWorkspaceRequest(
        root=root, request_id=identity["request_id"], run_id=identity["run_id"], task_id=task,
        status="DONE")) is not None
    with env.store.tasks.transition_guard(task):
        assert env.store.tasks.bind({"thread_id": env.thread, "task_id": task, "goal": "Report synthetic status",
                                     "now": time.time()}).status == "active"
    claim = env.store.claims.acquire({"thread_id": env.thread, "task_id": task, "reason": "scheduled_job_due",
                                      "now": time.time()})
    with env.store.tasks.transition_guard(task):
        assert env.store.tasks.update_status({"task_id": task, "status": "completed", "now": time.time()}).status == \
            "completed"
    assert env.store.claims.finish({"thread_id": env.thread, "claim_id": claim["claim_id"], "status": "finished",
                                    "now": time.time()})["status"] == "finished"


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name", ["1208", "1117"])
def test_a_real_monitor_run_with_empty_tool_output_folders_is_packed_put_back_and_survives_rollback(
        tmp_path, monkeypatch, channel, name, releases):
    """主控 12-18 04:3x：真实数据 57 个运行都有 work/blobs/tool_outputs，骨架规则一个都没打包。
    红（a2c8d25b6）：真实路径（SimpleAgent + Echo + 调度 + 后台主代理）跑出的一轮，补上留存回收工具输出后留下的两层
    空目录，结算后不打包。绿：打包、放回逐项一致（含两层空目录与权限），回退 1208/1117 旧版照常、旧运行不变。"""
    release = releases[name]
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    old_roots = [Path(_old(release, env, "write", task="old_task_0", key=f"old{0:021d}")["root"])]
    old_before = {root: _bodies(root) for root in old_roots}
    wiring.finish(ctx)
    job, run, task, root = _real_monitor_run(env, tmp_path)
    # Echo 不调工具，这一轮本身没有 blobs；留存回收工具输出后真实运行留下的正是这两层空目录。
    assert not (root / "work" / "blobs").exists()
    (root / "work" / "blobs" / "tool_outputs").mkdir(mode=0o700, parents=True)
    os.chmod(root / "work" / "blobs", 0o700)
    # 真实路径今天不结算：state.json 留 RUNNING，任务链接只在工作区会话库（结算证明读户级会话库），于是整目录留着。
    assert json.loads((root / "work" / "state.json").read_text())["status"] == "RUNNING"
    assert env.store.tasks.load(task) is None
    receipt = _maintain(env, now=NOW + timedelta(days=1))
    # （旧版那一轮另以 task_unverified 留着：旧写者不在户级会话库记任务链接，只退锁也不做。）
    assert receipt["packed_runs"] == 0 and receipt["kept"].get("run_open") == 1 and root.exists(), receipt
    _settle_like_the_closeout_writers(env, root)
    layout = _layout(root)
    assert {"work/blobs", "work/blobs/tool_outputs"} <= set(layout[0])
    answers = _readers(env, [(task, root)])
    receipt = _maintain(env, now=NOW + timedelta(days=2))
    assert receipt["packed_runs"] == 1 and not root.exists(), receipt
    assert {r: _bodies(r) for r in old_roots} == old_before
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    if name == "1117":
        _convert_for_1117(env)
    seen = _old(release, env, "probe", now=(NOW + timedelta(days=3)).timestamp(), run=run,
                product_scheduler=True)
    assert seen["maintenance"][0] is True and seen["maintenance"][1] in ("success", "partial"), seen
    assert seen["reserved"] == 0 and seen["waiting"] == [0, 0] and seen["active"] is False, seen
    assert seen["pending_before"] == seen["pending_after"] == 0, seen
    assert seen["jobs"] == [[job, 1], 0] and [run, "done"] in seen["history"] and seen["history"][-1] == 0, seen
    assert seen["status"] == sorted([r.name, "DONE", False] for r in old_roots), seen
    assert {r: _bodies(r) for r in old_roots} == old_before and not root.exists()
    wiring.finish(ctx)
    assert _readers(env, [(task, root)]) == answers
    from agent_py_agent.agent.user_space import restore_packed_run

    assert restore_packed_run(root) is True
    assert _layout(root) == layout
