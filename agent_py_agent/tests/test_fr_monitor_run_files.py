"""Settled background run workspaces lose six empty writer locks (the two shared ones stay); every body stays byte-identical.

Synthetic local/main and Feishu owners. Runs are written by the real task, claim and run-workspace writers.
A later maintenance clock ages the fresh files without touching bytes, OS locks or writers.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    FinishRunWorkspaceRequest,
    ensure_run_workspace,
    finish_run_workspace,
)
from agent_py_agent.tests._old_release_trees import release_1117, release_1208

NOW = datetime.now(UTC) + timedelta(hours=2)
BODIES = ("state.json", "task.yaml", "run_workspace.json", "timeline.jsonl", "refs/artifacts/manifest.json",
          "collab/messages.jsonl", "collab/findings.jsonl", "collab/blackboard.md")
# 父轮与仍在运行的子代理共写这两份（审查 537 P1），它们的锁保留；其余六把退役。
SHARED = ("state.json", "timeline.jsonl")
RETIRED = tuple(body for body in BODIES if body not in SHARED)


@pytest.fixture(params=["local", "feishu"])
def owner(tmp_path, request):
    base = ensure_my_agent_home(tmp_path / "store")
    identity = (OwnerIdentity.local_main() if request.param == "local"
                else OwnerIdentity.provider_user("feishu", "ou_run_lock_fixture"))
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    store = ConversationStore(Path(home.owner_home_dir) / "conversations")
    thread = store.threads.get_or_create({
        "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir), "now": time.time(),
        "canonical_user_id": identity.owner_id, "channel": "tui" if request.param == "local" else "feishu",
        "channel_conversation_id": "monitor", "channel_user_id": identity.owner_id,
    })
    return SimpleNamespace(home=home, store=store, thread=thread.thread_id, channel=request.param)


def _legacy_collaboration_files(work):
    """存量锁回收测试也要覆盖已有的协作和产物记录，使用正式入口建立这些文件和锁。"""
    from agent_py_agent.agent.common.json_io import write_private_text_file_atomic

    identity = json.loads((work / "run_workspace.json").read_bytes())
    manifest = {key: identity[key] for key in ("task_id", "request_id", "run_id", "owner_id", "owner_home")}
    manifest.update(version=1, artifacts=[], updated_at=identity["updated_at"])
    for leaf, content in (("collab/blackboard.md", "# Blackboard\n\n"), ("collab/messages.jsonl", ""),
                          ("collab/findings.jsonl", ""), ("refs/artifacts/manifest.json", json.dumps(manifest))):
        write_private_text_file_atomic(work / leaf, content)


def _run(o, n, *, status="DONE", link="completed", finish=True):
    """One scheduled run through the original writers: task link, claim, run workspace, closeout."""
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
        owner_home=str(o.home.owner_home_dir), source="background_main_agent", task_link_store="conversations"))
    _legacy_collaboration_files(paths.work_dir)
    if finish:
        assert finish_run_workspace(FinishRunWorkspaceRequest(root=paths.root, request_id=task, run_id=task,
                                                              task_id=task, status=status)) is not None
        with o.store.tasks.transition_guard(task):
            assert o.store.tasks.update_status({"task_id": task, "status": link, "now": time.time()}).status == link
        assert o.store.claims.finish({"thread_id": o.thread, "claim_id": claim["claim_id"], "status": "finished",
                                      "now": time.time()})["status"] == "finished"
    return task, paths.root / "work"


def _locks(work):
    return [work / (body + ".lock") for body in RETIRED]


def _snapshot(paths):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode, p.stat().st_ino) for p in paths}


def _tree(root):
    """Every regular file of the synthetic store, with its bytes, mtime, mode and inode."""
    files = {}
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if name in ("runtime.db", "runtime.db-wal", "runtime.db-shm"):
                continue
            path = Path(folder) / name
            info = path.lstat()
            files[path] = (hashlib.sha256(path.read_bytes()).hexdigest(), info.st_mtime_ns, info.st_mode, info.st_ino)
    return files


def _maintain(home, *, now=NOW, ticks=64):
    """The public owner pass, then its own continuation ticks until the run page is complete."""
    retired = 0
    for _ in range(ticks):
        assert owner_maintenance.run_owner_retention_if_due(home, now=now.timestamp()).ran
        marker = json.loads((Path(home.owner_home_dir) / "data" / "maintenance.json").read_text())
        receipt = marker.get("run_workspace_locks", {})
        retired += receipt.get("retired", 0)
        if receipt.get("partial") is not True:
            return {**receipt, "retired": retired}
    pytest.fail("bounded run page did not finish")


def _page(home, *, now=NOW, since=None):
    """The same page with the real ports, called directly, until complete."""
    cursor, total, kept = None, 0, {}
    for _ in range(64):
        receipt = owner_maintenance._run_workspace_lock_page(
            home, SimpleNamespace(legal_hold=False, load_errors=()), now.timestamp(), cursor,
            {"run_workspace_locks": {"since": since}} if since else {})
        total += receipt["retired"]
        for key, value in receipt["kept"].items():
            kept[key] = kept.get(key, 0) + value
        if not receipt["partial"]:
            return total, kept
        cursor = receipt["cursor"]
    pytest.fail("bounded run page did not finish")


def test_settled_runs_lose_only_their_six_unshared_locks(owner):
    runs = [_run(owner, n) for n in range(10)]
    bodies = [work / body for _, work in runs for body in BODIES]
    task_files = [p for task, _ in runs for p in (owner.store.storage.task_path(task),)]
    before = _snapshot(bodies + task_files)
    assert all(lock.is_file() for _, work in runs for lock in _locks(work))
    receipt = _maintain(owner.home)
    assert receipt["retired"] == 60
    assert [lock for _, work in runs for lock in _locks(work) if lock.exists()] == []
    assert all((work / (body + ".lock")).is_file() for _, work in runs for body in SHARED)
    assert _snapshot(before) == before
    # The task link's own writer lock is not ours: it stays with its body.
    assert all(p.with_name(p.name + ".lock").is_file() for p in task_files)
    # A second pass finds nothing left and changes nothing.
    assert _page(owner.home)[0] == 0 and _snapshot(before) == before


def test_a_page_changes_nothing_but_the_retired_locks(owner):
    """Task links, claims, wakes, scheduler and notification files: no byte, mtime or inode moves."""
    settled = [_run(owner, n) for n in range(30, 33)]
    open_run = _run(owner, 33, finish=False)
    before = _tree(owner.home.root)
    assert _page(owner.home)[0] == 18
    after = _tree(owner.home.root)
    assert set(before) - set(after) == {lock for _, work in settled for lock in _locks(work)}
    assert set(after) <= set(before)
    assert {path: after[path] for path in after} == {path: before[path] for path in after}
    assert all(lock.exists() for lock in _locks(open_run[1]))


def test_young_open_resumable_and_busy_runs_keep_their_locks(owner, monkeypatch):
    young = _run(owner, 1)
    resumable = _run(owner, 3, link="interrupted")
    guided = _run(owner, 4)
    owner.store.guidance.append({"target_type": "task", "target_id": guided[0], "message": "Synthetic follow-up"})
    scheduled = _run(owner, 5)
    store_json = Path(owner.home.owner_home_dir) / "data" / "scheduler" / "store.json"
    store_json.parent.mkdir(parents=True, exist_ok=True)
    store_json.write_text(json.dumps({"schema_version": "scheduler_store.v1", "owner": {}, "updated_at": 0,
                                      "runs": {}, "jobs": {"job_x": {"cancel_pending_run_ids": [scheduled[0]]}}}))
    held = _run(owner, 6)
    open_run = _run(owner, 2, finish=False)  # last: its claim is still running
    kept_runs = (open_run, resumable, guided, scheduled, held)
    snapshot = _snapshot([lock for _, work in kept_runs for lock in _locks(work)])
    # Young: the real clock, inside the settle grace.
    assert _page(owner.home, now=datetime.now(UTC))[0] == 0
    assert all(lock.exists() for _, work in (young, *kept_runs) for lock in _locks(work))
    entered, release = threading.Event(), threading.Event()

    def writer():
        # timeline.jsonl 的锁现在保留不退役（审查 537 P1），改用会退役的 run_workspace.json 锁模拟忙碌写者。
        with locked_json_path(held[1] / "run_workspace.json"):
            entered.set()
            release.wait(30)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert entered.wait(30)
        retired, kept = _page(owner.home)
    finally:
        release.set()
        thread.join(30)
    assert retired == 6  # only the young run, now settled under the later clock
    assert not any(lock.exists() for lock in _locks(young[1]))
    # The open run (state RUNNING) now reaches its task proof like a finished one; its link is still active.
    assert kept.get("task_open", 0) >= 2
    assert kept.get("guidance_pending") == 1 and kept.get("scheduler_pending") == 1 and kept.get("writer_busy") == 1
    assert _snapshot(snapshot) == snapshot


def test_late_writes_recreate_their_lock_and_a_late_stop_still_works(owner):
    task, work = _run(owner, 7)
    state_before = (work / "state.json").read_bytes()
    assert _page(owner.home)[0] == 6
    # A duplicate closeout (gateway recovery after a restart) takes the state lock again and changes nothing.
    assert finish_run_workspace(FinishRunWorkspaceRequest(root=work.parent, request_id=task, run_id=task,
                                                          task_id=task, status="DONE")) is not None
    assert (work / "state.json").read_bytes() == state_before and (work / "state.json.lock").is_file()
    # A late status change of the finished task (control service stop of a completed run) still works.
    with owner.store.tasks.transition_guard(task):
        assert owner.store.tasks.update_status({"task_id": task, "status": "cancelled",
                                                "now": time.time()}).status == "cancelled"
    # The closeout only takes the two kept locks: nothing retired came back.
    assert _page(owner.home)[0] == 0
    # A late writer of a retired body recreates its lock on demand through the same lock primitive.
    with locked_json_path(work / "task.yaml"):
        pass
    assert (work / "task.yaml.lock").is_file()
    # The recreated lock is young: a pass inside the grace keeps it; a pass after the grace retires it again.
    assert _page(owner.home, now=datetime.now(UTC) + timedelta(minutes=30))[0] == 0
    assert _page(owner.home)[0] == 1
    assert (work / "state.json").read_bytes() == state_before


def test_a_crash_between_unlinks_leaves_a_state_the_next_pass_finishes(owner, monkeypatch):
    from agent_py_agent.agent.user_space import run_workspace_locks

    task, work = _run(owner, 8)
    bodies = _snapshot([work / body for body in BODIES])
    calls = []
    original = os.unlink

    def crash_after_three(name, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and str(name).endswith(".lock"):
            if len(calls) == 3:
                raise OSError("synthetic crash")
            calls.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(run_workspace_locks.os, "unlink", crash_after_three)
    assert _page(owner.home)[0] == 3
    monkeypatch.setattr(run_workspace_locks.os, "unlink", original)
    # The directory changed with our own unlinks: inside the grace the rest waits, after it the rest goes.
    assert _page(owner.home, now=datetime.now(UTC) + timedelta(minutes=30))[0] == 0
    assert _page(owner.home)[0] == 3
    assert not any(lock.exists() for lock in _locks(work))
    assert _snapshot(bodies) == bodies


def test_a_crash_before_the_marker_is_saved_is_finished_by_the_next_pass(owner, monkeypatch):
    """The pass dies after its unlinks but before maintenance.json moves; the next pass starts over and ends clean."""
    runs = [_run(owner, n) for n in range(40, 42)]
    bodies = _snapshot([work / body for _, work in runs for body in BODIES])
    original = owner_maintenance._write_maintenance_result

    def crash(*args, **kwargs):
        # While this round's retention scan is still partial the run page waits and unlinks nothing
        # (owner_maintenance._run_page_waits_for_scan); only the pass whose run page did unlink dies here.
        if any(not lock.exists() for _, work in runs for lock in _locks(work)):
            raise OSError("synthetic crash before the marker is saved")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner_maintenance, "_write_maintenance_result", crash)
    with pytest.raises(OSError, match="synthetic crash"):
        for _ in range(64):
            owner_maintenance.run_owner_retention_if_due(owner.home, now=NOW.timestamp())
    # The crashed pass already unlinked locks, but its receipt was never written.
    marker = Path(owner.home.owner_home_dir) / "data" / "maintenance.json"
    assert not marker.exists() or json.loads(marker.read_text()).get("run_workspace_locks", {}).get("retired", 0) == 0
    monkeypatch.setattr(owner_maintenance, "_write_maintenance_result", original)
    receipt = _maintain(owner.home)
    assert receipt["partial"] is False
    assert not any(lock.exists() for _, work in runs for lock in _locks(work))
    assert _snapshot(bodies) == bodies


def test_runs_before_the_recorded_start_are_never_visited(owner):
    _, work = _run(owner, 9)
    later = (NOW + timedelta(days=3)).date().isoformat()
    assert _page(owner.home, now=NOW + timedelta(days=3), since=later) == (0, {})
    assert all(lock.exists() for lock in _locks(work))


def test_idle_page_cost_stays_small(owner):
    for n in range(20, 30):
        _run(owner, n)
    _page(owner.home)
    samples = []
    for _ in range(100):
        start = time.thread_time()
        _page(owner.home)
        samples.append((time.thread_time() - start) * 1000)
    samples.sort()
    # Ten already-retired runs: every tick re-checks them; p50 must stay within a few milliseconds of CPU.
    assert samples[50] < 25


# 旧版源码树在用例里才取（环境变量优先，否则从 Git 取原样提交）
_OLD = [("1208", release_1208), ("1117", release_1117)]
_OLD_SCRIPT = r"""
import json, sys, time
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import owner_maintenance, run_workspace as rw
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home, home_paths_with_owner
owner, task, work = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
assert rw.__file__.startswith(sys.argv[4]), rw.__file__
store = ConversationStore(owner / "conversations")
link = store.tasks.load(task)
state = json.loads((work / "state.json").read_text())
done = rw.finish_run_workspace(rw.FinishRunWorkspaceRequest(root=work.parent, request_id=task, run_id=task,
                                                            task_id=task, status="DONE"))
with store.tasks.transition_guard(task):
    late = store.tasks.update_status({"task_id": task, "status": "cancelled", "now": time.time()})
# The old owner maintenance pass over a marker that carries run_workspace_locks.
base = ensure_my_agent_home(Path(sys.argv[7]))
identity = (OwnerIdentity.local_main() if sys.argv[8] == "local"
            else OwnerIdentity.provider_user("feishu", "ou_run_lock_fixture"))
maintained = owner_maintenance.run_owner_retention_if_due(home_paths_with_owner(base, ensure_owner_home(base.root, identity)),
                                                          now=time.time() + 3 * 86400)
print(json.dumps({"link": link.status, "state": state["status"], "closeout": done is not None,
                  "late": late.status, "state_lock": (work / "state.json.lock").is_file(),
                  "maintenance": [maintained.ran, maintained.status]}))
"""


@pytest.mark.parametrize("release,tree", _OLD, ids=[name for name, _ in _OLD])
def test_old_releases_read_and_write_runs_whose_locks_were_retired(owner, release, tree):
    tree = tree()
    from agent_py_agent.cli.kept_export import export_person

    task, work = _run(owner, 11)
    # The public pass, so the marker the old release reads carries this release's run_workspace_locks receipt.
    assert _maintain(owner.home)["retired"] == 6
    export_person(Path(owner.home.owner_home_dir))
    state = (work / "state.json").read_bytes()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path(owner.home.root).parent),
           "MY_AGENT_HOME": str(owner.home.root), "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[5]); exec(sys.argv[6])",
                           str(owner.home.owner_home_dir), task, str(work), str(tree), str(tree), _OLD_SCRIPT,
                           str(owner.home.root), owner.channel],
                          env=env, capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stderr[-2000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result == {"link": "completed", "state": "DONE", "closeout": True, "late": "cancelled",
                      "state_lock": True, "maintenance": [True, "success"]}
    assert (work / "state.json").read_bytes() == state
    # Re-update: the old closeout and late stop only took the two kept locks, so nothing is left to retire.
    assert _page(owner.home)[0] == 0
    assert all((work / (body + ".lock")).is_file() for body in SHARED)
    assert not any(lock.exists() for lock in _locks(work))
    assert (work / "state.json").read_bytes() == state
