"""B1 lockid：发现层补关 TaskRun 前先锁外只读预检代理树，树终态 CAS 必拒的候选不再叠取全部关联目录锁。

来源：2026-12-01 60-TUI 实测 `/status.health.lock_timing.slow_holds`，`_reconcile_terminal_conversation_task_runs`
持 CONV_TASK 锁超 1 s 共 1,163 次（合计 1,460 s，最长 1.74 s）。护航实测：真机 209 个工作区各有一个关联目录，
每个候选每轮叠取 209 把 transition_guard 并重读 209 次关联（SQL 之前就约 317 ms），而代理树仍活跃的候选每轮都被
树终态 CAS 拒绝（agent_tree_active，且已开 BEGIN IMMEDIATE），什么也没关。锁定：
- 约 200 个关联目录、代理树未终态 → 一把目录锁都不取、不调 CAS，TaskRun 保持打开（改前取满 200 把）；
- 代理树已终态 → 锁外解析关联，按排序目录取全部锁，锁内核对文件代次并 CAS，各关一次；
- 预检只会少关：树后来终态，下一轮照常关闭；
- 锁前阶段关联被新建或被重新激活 → 锁内重读看见 → 保持打开；
- 发现层与运行时收口边并发 → 恰好一次 task_run.closed。
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_tasks import TaskStore
from agent_py_agent.agent.conversation.task_run_closeout import reconcile_task_run_closeout
from agent_py_agent.agent.owner_wake_discovery import _reconcile_terminal_conversation_task_runs
from agent_py_agent.agent.runtime_db import repository as runtime_repository
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

# 模拟真机工作区规模（209 个）的关联目录个数。
_LINK_DIR_COUNT = 200


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


@pytest.fixture
def guards(monkeypatch):
    """按线程记录 CONV_TASK transition_guard 的持有深度与取锁目录顺序，仍委托原文件锁。"""
    original = TaskStore.transition_guard
    held: Counter = Counter()
    entered: list[Path] = []

    @contextmanager
    def tracked(self, task_id, *, blocking=True):
        with original(self, task_id, blocking=blocking):
            held[threading.get_ident()] += 1
            entered.append(Path(self.storage.tasks_dir))
            try:
                yield
            finally:
                held[threading.get_ident()] -= 1

    monkeypatch.setattr(TaskStore, "transition_guard", tracked)
    return {"held": held, "entered": entered}


class _RecordingRepo:
    """真实仓库的代理：记录每次调用当时本线程是否持有 CONV_TASK 锁，可先跑钩子、再睡一会儿，最后调真实方法。"""

    def __init__(self, repo: RuntimeRepository, guards: dict, hooks: dict | None = None, delay: float = 0.0) -> None:
        self._repo = repo
        self._guards = guards
        self._delay = delay
        self.hooks = dict(hooks or {})
        self.calls: list[tuple[str, bool]] = []
        self.results: list[dict] = []

    def __getattr__(self, name):
        target = getattr(self._repo, name)
        if not callable(target):
            return target

        def call(*args, **kwargs):
            self.calls.append((name, self._guards["held"][threading.get_ident()] > 0))
            hook = self.hooks.get(name)
            if hook is not None:
                hook(*args, **kwargs)
            if self._delay:
                time.sleep(self._delay)
            result = target(*args, **kwargs)
            if name == "settle_task_run_if_agent_tree_terminal":
                self.results.append(result)
            return result

        return call


def _link_dirs(home: Path, count: int) -> tuple[Path, ...]:
    root = home / "workspace" / "runtime" / "workspaces"
    folders = []
    for index in range(count):
        folder = root / f"ws-{index:03d}" / "conversations" / "tasks"
        folder.mkdir(parents=True, exist_ok=True)
        folders.append(folder)
    return tuple(folders)


def _write_link(folder: Path, task_id: str, status: str) -> None:
    (folder / f"{task_id}.json").write_text(json.dumps({"task_id": task_id, "status": status}), encoding="utf-8")


def _root_run(repo: RuntimeRepository, task_id: str, *, settle: bool = True, owner_id="local/main") -> dict[str, str]:
    """登记一次根执行轮；settle=True 时按主链收口为 done。"""
    created = repo.record_run_creation(
        owner_id=owner_id, goal="g", conversation_task_id=task_id, run_id=task_id, role="main",
    )
    if settle:
        repo.settle_agent_run(agent_run_id=created["agent_run_id"], status="done", attempt_id=created["attempt_id"])
    return created


def _task_run(repo: RuntimeRepository, task_run_id: str):
    with repo._runtime_connection() as borrowed_runtime:
        return borrowed_runtime.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (task_run_id,)).fetchone()


def _closed_events(repo: RuntimeRepository, task_run_id: str) -> list[dict]:
    with repo._runtime_connection() as borrowed_runtime:
        rows = borrowed_runtime.execute(
            "SELECT payload_json FROM runtime_events WHERE task_run_id = ? AND event_type = 'task_run.closed'",
            (task_run_id,),
        ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _active_tree(repo: RuntimeRepository, task_id: str, link: str | None) -> dict[str, str]:
    """终态关联配仍在跑的根，或没有关联配已收口的根加仍在跑的子代理：两种都是树终态 CAS 必拒的候选。"""
    if link:
        return _root_run(repo, task_id, settle=False)
    created = _root_run(repo, task_id)
    repo.record_run_creation(owner_id="local/main", goal="g", run_id=f"{task_id}-child", role="subagent",
                             parent_run_id=task_id)
    return created


@pytest.mark.parametrize("link", ["completed", None])
def test_active_tree_candidate_takes_no_guard_across_many_link_dirs(home, guards, link):
    repo = RuntimeRepository(home / "runtime.db")
    created = _active_tree(repo, "task-busy", link)
    folders = _link_dirs(home, _LINK_DIR_COUNT)
    if link:
        _write_link(folders[7], "task-busy", link)
    recording = _RecordingRepo(repo, guards)

    _reconcile_terminal_conversation_task_runs(recording, {"task-busy": {link}} if link else {}, folders)

    # 改前：取满 200 把目录锁、重读 200 次关联，再开写事务被 agent_tree_active 拒绝。
    assert guards["entered"] == []
    assert "settle_task_run_if_agent_tree_terminal" not in [name for name, _held in recording.calls]
    assert ("preview_task_run_agent_tree", False) in recording.calls
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0
    assert _closed_events(repo, created["task_run_id"]) == []


@pytest.mark.parametrize(
    ("link", "reason"), [("completed", "conversation_task_completed"), (None, "no_conversation_task")],
)
def test_terminal_tree_still_closes_under_sorted_guards(home, guards, link, reason):
    repo = RuntimeRepository(home / "runtime.db")
    created = _root_run(repo, "task-done")
    folders = _link_dirs(home, _LINK_DIR_COUNT)
    if link:
        _write_link(folders[123], "task-done", link)
    recording = _RecordingRepo(repo, guards)

    _reconcile_terminal_conversation_task_runs(recording, {"task-done": {link}} if link else {}, tuple(reversed(folders)))

    # 树证明不持关联锁，写入前按排序目录尝试原任务锁。
    assert guards["entered"] == sorted(folders)
    assert ("settle_task_run_if_agent_tree_terminal", False) in recording.calls
    row = _task_run(repo, created["task_run_id"])
    assert (row["status"], row["closed_at"] > 0) == ("done", True)
    [closed] = _closed_events(repo, created["task_run_id"])
    assert (closed["operator"], closed["reason"]) == ("wake-discovery-task-run-reconcile", reason)


def test_skipped_candidate_closes_once_its_tree_turns_terminal(home, guards):
    repo = RuntimeRepository(home / "runtime.db")
    created = _root_run(repo, "task-later")
    child = repo.record_run_creation(owner_id="local/main", goal="g", run_id="task-later-child", role="subagent",
                                     parent_run_id="task-later")
    folders = _link_dirs(home, 3)

    _reconcile_terminal_conversation_task_runs(repo, {}, folders)
    assert guards["entered"] == [] and _task_run(repo, created["task_run_id"])["closed_at"] == 0

    repo.settle_agent_run(agent_run_id=child["agent_run_id"], status="done", attempt_id=child["attempt_id"])
    _reconcile_terminal_conversation_task_runs(repo, {}, folders)

    assert _task_run(repo, created["task_run_id"])["closed_at"] > 0
    [closed] = _closed_events(repo, created["task_run_id"])
    assert closed["reason"] == "no_conversation_task"


def test_link_created_during_pre_lock_db_reads_keeps_task_run_open(home, guards):
    repo = RuntimeRepository(home / "runtime.db")
    created = _root_run(repo, "task-born")
    folders = _link_dirs(home, 3)

    # 锁前的 runtime.db 读取期间，会话任务关联被新建（等同 TaskStore.bind 落盘）。
    def bind_link(*_args, **_kwargs):
        _write_link(folders[1], "task-born", "active")

    recording = _RecordingRepo(repo, guards, {"main_agent_run_for_task": bind_link})

    _reconcile_terminal_conversation_task_runs(recording, {}, folders)

    assert "settle_task_run_if_agent_tree_terminal" not in [name for name, _held in recording.calls]
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0
    assert _closed_events(repo, created["task_run_id"]) == []


def test_terminal_link_reactivated_before_witness_keeps_task_run_open(home, guards):
    repo = RuntimeRepository(home / "runtime.db")
    created = _root_run(repo, "task-again")
    folders = _link_dirs(home, 3)
    _write_link(folders[0], "task-again", "completed")

    # 扫描看到 completed 之后、规范快照读取之前，关联被重新绑定为 active。
    def rebind(*_args, **_kwargs):
        _write_link(folders[0], "task-again", "active")

    recording = _RecordingRepo(repo, guards, {"next_open_task_runs_reconcile_page": rebind})

    _reconcile_terminal_conversation_task_runs(recording, {"task-again": {"completed"}}, folders)

    assert guards["entered"] == []
    assert "settle_task_run_if_agent_tree_terminal" not in [name for name, _held in recording.calls]
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0


def test_slow_link_read_leaves_transition_available_and_bind_preserves_terminal(home, guards, monkeypatch):
    repo = RuntimeRepository(home / "runtime.db")
    store = ConversationStore(_link_dirs(home, 1)[0].parent)
    thread = store.threads.get_or_create({"canonical_user_id": "contended", "now": 10.0})
    task_id = "task-contended"
    store.tasks.bind({"task_id": task_id, "thread_id": thread.thread_id, "now": 20.0})
    store.tasks.update_status({"task_id": task_id, "status": "completed", "now": 30.0})
    created = _root_run(repo, task_id)
    read_started = threading.Event()
    allow_read = threading.Event()
    bind_finished = threading.Event()
    original = TaskStore.load

    def slow_load(self, selected):
        if selected == task_id and threading.current_thread() is discovery:
            read_started.set()
            assert allow_read.wait(10)
        return original(self, selected)

    def bind_again():
        with store.tasks.transition_guard(task_id):
            store.tasks.bind({"task_id": task_id, "thread_id": thread.thread_id, "status": "active",
                              "goal": "迟到绑定", "now": 40.0})
        bind_finished.set()

    monkeypatch.setattr(TaskStore, "load", slow_load)
    discovery = threading.Thread(
        target=_reconcile_terminal_conversation_task_runs,
        args=(repo, {task_id: {"completed"}}, (store.storage.tasks_dir,)),
    )
    binder = threading.Thread(target=bind_again)
    discovery.start()
    try:
        assert read_started.wait(10)
        binder.start()
        assert bind_finished.wait(3)
    finally:
        allow_read.set()
        discovery.join(timeout=10)
        if binder.ident is not None:
            binder.join(timeout=10)
    assert not discovery.is_alive() and not binder.is_alive()
    link = store.tasks.load(task_id)
    assert (link.task_id, link.thread_id, link.status) == (task_id, thread.thread_id, "completed")
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0

    _reconcile_terminal_conversation_task_runs(repo, {task_id: {"completed"}}, (store.storage.tasks_dir,))
    assert _task_run(repo, created["task_run_id"])["closed_at"] > 0
    assert len(_closed_events(repo, created["task_run_id"])) == 1


@pytest.mark.parametrize("replacement", [{"task_id": "task-swap", "status": "active"},
                                          {"task_id": "foreign-task", "status": "completed"}])
def test_link_generation_change_before_guard_does_not_close(home, monkeypatch, replacement):
    repo = RuntimeRepository(home / "runtime.db")
    created = _root_run(repo, "task-swap")
    folder, = _link_dirs(home, 1)
    _write_link(folder, "task-swap", "completed")
    original = TaskStore.transition_guard

    def replace_before_guard(store, task_id, *, blocking=True):
        uncommitted = folder / "other-generation.json"
        uncommitted.write_text(json.dumps(replacement), encoding="utf-8")
        uncommitted.replace(folder / f"{task_id}.json")
        return original(store, task_id, blocking=blocking)

    monkeypatch.setattr(TaskStore, "transition_guard", replace_before_guard)
    _reconcile_terminal_conversation_task_runs(repo, {"task-swap": {"completed"}}, (folder,))
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0
    assert _closed_events(repo, created["task_run_id"]) == []


@pytest.mark.parametrize("owner_id", ["local/main", "feishu/user/ou-contended"])
def test_tree_proof_and_contended_task_guard_do_not_block_each_other(home, guards, monkeypatch, owner_id):
    repo = RuntimeRepository(home / "runtime.db")
    task_id = "task-proof"
    created = _root_run(repo, task_id, owner_id=owner_id)
    folder, = _link_dirs(home, 1)
    _write_link(folder, task_id, "completed")
    store = ConversationStore(folder.parent, initialize=False)
    proof_started = threading.Event()
    allow_proof = threading.Event()
    discovery_finished = threading.Event()
    original = runtime_repository._task_tree_has_unsettled_effects

    def pause_tree_proof(conn, task_run_id):
        if conn.in_transaction and threading.current_thread() is discovery:
            proof_started.set()
            assert allow_proof.wait(10)
        return original(conn, task_run_id)

    recording = _RecordingRepo(repo, guards)

    def reconcile():
        _reconcile_terminal_conversation_task_runs(recording, {task_id: {"completed"}}, (folder,))
        discovery_finished.set()

    monkeypatch.setattr(runtime_repository, "_task_tree_has_unsettled_effects", pause_tree_proof)
    discovery = threading.Thread(target=reconcile)
    discovery.start()
    try:
        assert proof_started.wait(10)
        assert guards["held"][discovery.ident] == 0
        with store.tasks.transition_guard(task_id):
            allow_proof.set()
            assert discovery_finished.wait(3)
    finally:
        allow_proof.set()
        discovery.join(timeout=10)
    assert not discovery.is_alive()
    assert recording.results == [{"settled": False, "reason": "task_run_commit_guard_unavailable"}]
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0
    assert repo.get_task(task_id)["owner_id"] == owner_id
    assert store.tasks.load(task_id).status == "completed"
    assert _closed_events(repo, created["task_run_id"]) == []

    _reconcile_terminal_conversation_task_runs(recording, {task_id: {"completed"}}, (folder,))
    assert _task_run(repo, created["task_run_id"])["closed_at"] > 0
    assert len(_closed_events(repo, created["task_run_id"])) == 1


def test_existing_sqlite_writer_defers_without_acquiring_task_guard(home, guards):
    repo = RuntimeRepository(home / "runtime.db")
    task_id = "task-db-writer"
    created = _root_run(repo, task_id)
    folder, = _link_dirs(home, 1)
    _write_link(folder, task_id, "completed")
    recording = _RecordingRepo(repo, guards)
    discovery = threading.Thread(target=_reconcile_terminal_conversation_task_runs,
                                 args=(recording, {task_id: {"completed"}}, (folder,)))
    with repo.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        discovery.start()
        discovery.join(timeout=3)
        finished_while_busy = not discovery.is_alive()
    discovery.join(timeout=10)

    assert finished_while_busy
    assert guards["entered"] == []
    assert recording.results == [{"settled": False, "reason": "task_run_writer_busy"}]
    assert _task_run(repo, created["task_run_id"])["closed_at"] == 0
    assert _closed_events(repo, created["task_run_id"]) == []


def test_discovery_and_runtime_edge_settle_exactly_once(home, guards):
    repo = RuntimeRepository(home / "runtime.db")
    created = _root_run(repo, "task-twice")
    folders = _link_dirs(home, 3)
    _write_link(folders[2], "task-twice", "completed")
    discovery = _RecordingRepo(repo, guards, delay=0.05)
    runtime_edge = _RecordingRepo(repo, guards, delay=0.05)
    store = ConversationStore(folders[2].parent, initialize=False)
    start = threading.Barrier(2, timeout=30)
    edge_results: list[dict] = []

    def run_discovery():
        start.wait()
        _reconcile_terminal_conversation_task_runs(discovery, {"task-twice": {"completed"}}, folders)

    def run_edge():
        start.wait()
        edge_results.append(reconcile_task_run_closeout(runtime_edge, store, task_run_id=created["task_run_id"], apply=True))

    threads = [threading.Thread(target=run_discovery), threading.Thread(target=run_edge)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(thread.is_alive() for thread in threads)
    assert len(edge_results) == 1
    settled = [bool(result.get("settled")) for result in discovery.results + runtime_edge.results]
    assert settled.count(True) == 1
    row = _task_run(repo, created["task_run_id"])
    assert (row["status"], row["closed_at"] > 0) == ("done", True)
    assert len(_closed_events(repo, created["task_run_id"])) == 1
