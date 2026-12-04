"""确定性交错检验唤醒对账对扫描覆盖率、任务终态及原字条版本的要求。"""

import sqlite3
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.conversation import input_dependencies, runtime
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


class _ImmediateExecutor:
    def submit(self, fn):
        future = Future()
        future.set_result(fn())
        return future


def _scheduler(owner_home, repo, load_report):
    scheduler = runtime._BackgroundSchedulerTickMixin()
    scheduler.runtime = SimpleNamespace(agent=SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=owner_home),
        subagents=SimpleNamespace(runtime_db=repo),
        conversation_store=SimpleNamespace(
            storage=SimpleNamespace(tasks_dir=owner_home / "links"),
            tasks=SimpleNamespace(
                load_report=load_report,
                transition_guard=lambda *args, **kwargs: nullcontext(),
            ),
        ),
    ))
    return scheduler


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
def test_reconcile_waits_for_complete_scan_and_confirms_terminal_link(tmp_path, monkeypatch, channel):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    rows = {
        task_id: dict(repo.upsert_wake(root_task_id=task_id, next_due_at=5000.0))
        for task_id in ("terminal", "absent", "active", "unreadable")
    }

    def load_report(task_id):
        match task_id:
            case "absent":
                return None, None
            case "unreadable":
                return None, {"error_type": "OSError"}
            case "active":
                return SimpleNamespace(status="active"), None
        return SimpleNamespace(status="completed", thread_id="thread"), None

    calls = []
    token = object()

    def scan(*_args, cursor=None, **_kwargs):
        calls.append(cursor)
        return SimpleNamespace(task_ids=(), complete=cursor is token, cursor=token if cursor is None else None)

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", scan)
    monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", _ImmediateExecutor)
    scheduler = _scheduler(owner_home, repo, load_report)

    scheduler._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
    assert {row["root_task_id"] for row in repo.list_pending_wakes()} == set(rows)

    for _ in range(3):
        scheduler._advance_wake_reconcile(now=1001.0, deadline=float("inf"))

    assert calls == [None, token]
    assert {row["root_task_id"] for row in repo.list_pending_wakes()} == set(rows) - {"terminal"}


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
@pytest.mark.parametrize("change", ["reordered", "claimed"])
def test_terminal_reconcile_preserves_wake_changed_after_observation(tmp_path, monkeypatch, channel, change):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    original = dict(repo.upsert_wake(root_task_id="terminal", next_due_at=900.0))
    changed = None

    def load_report(task_id):
        nonlocal changed
        if task_id == "terminal" and changed is None:
            if change == "reordered":
                changed = dict(repo.upsert_wake(root_task_id=task_id, next_due_at=5000.0))
            else:
                [changed] = repo.pop_due_wakes(now=1000.0)
        return SimpleNamespace(status="completed", thread_id="thread"), None

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: SimpleNamespace(
        complete=True, task_ids=("terminal",), cursor=None,
    ))

    scheduler = _scheduler(owner_home, repo, load_report)
    scheduler._reconcile_wake_queue(now=1000.0)

    assert changed is not None
    assert repo.read_runtime_wake(original["wake_id"]) == changed


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
@pytest.mark.parametrize(("reason", "retry_at"), [
    ("source_changed", 1002.0),
    ("task_lock_busy", 1002.0),
    ("source_unreadable", 1301.0),
])
def test_reconcile_retry_preserves_wake_and_respects_discovery_state(tmp_path, monkeypatch, channel, reason, retry_at):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    original = dict(repo.upsert_wake(root_task_id="terminal", next_due_at=5000.0))
    calls = []

    def scan(*_args, cursor=None, **_kwargs):
        calls.append(cursor)
        return SimpleNamespace(complete=False, cursor=None, stop_reason=reason, task_ids=())

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", scan)
    monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", _ImmediateExecutor)
    scheduler = _scheduler(owner_home, repo, lambda _task: pytest.fail("不完整扫描不得复核终态"))

    scheduler._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
    scheduler._advance_wake_reconcile(now=1001.0, deadline=float("inf"))
    if retry_at == 1301.0:
        scheduler._advance_wake_reconcile(now=1002.0, deadline=float("inf"))
        scheduler._advance_wake_reconcile(now=1300.0, deadline=float("inf"))
    assert calls == [None]
    scheduler._advance_wake_reconcile(now=retry_at, deadline=float("inf"))
    assert calls == [None, None]
    assert repo.read_runtime_wake(original["wake_id"]) == original


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
def test_complete_scan_keeps_input_deadline_when_current_link_is_unreadable(tmp_path, monkeypatch, channel):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    original = dict(repo.upsert_wake(
        root_task_id="waiting", next_due_at=5000.0, kind="task_input_deadline",
    ))
    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: SimpleNamespace(
        complete=True, task_ids=("waiting",), cursor=None,
    ))

    def refuse_schedule(*args, **kwargs):
        pytest.fail("当前关联读取失败，不得重新排期或回收原期限")

    monkeypatch.setattr(input_dependencies, "_schedule_input_deadline", refuse_schedule)
    scheduler = _scheduler(owner_home, repo, lambda _task: (None, {"error_type": "PermissionError"}))
    scheduler._reconcile_wake_queue(now=1000.0)

    assert repo.read_runtime_wake(original["wake_id"]) == original


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
@pytest.mark.parametrize("change", ["claimed", "registered_after_snapshot"])
def test_goal_reconcile_preserves_existing_open_wake(tmp_path, monkeypatch, channel, change):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    original = None
    if change == "claimed":
        repo.upsert_wake(root_task_id="goal", next_due_at=900.0)
        [original] = repo.pop_due_wakes(now=1000.0)

    def load_report(task_id):
        nonlocal original
        if original is None:
            original = dict(repo.upsert_wake(root_task_id=task_id, next_due_at=5000.0))
        return SimpleNamespace(status="active", thread_id="thread"), None

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: SimpleNamespace(
        complete=True, task_ids=("goal",), cursor=None,
    ))
    scheduler = _scheduler(owner_home, repo, load_report)
    scheduler._task_has_active_goal = lambda task_id: True
    scheduler._task_work_kind = lambda task_id: "task"

    scheduler._reconcile_wake_queue(now=1000.0)

    assert original is not None
    assert repo.read_runtime_wake(original["wake_id"]) == original


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
@pytest.mark.parametrize("action", ["insert", "delete"])
def test_reconcile_writer_busy_retries_next_tick_without_sqlite_wait(tmp_path, monkeypatch, channel, action):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    if action == "delete":
        repo.upsert_wake(root_task_id="goal", next_due_at=5000.0)
    status = "completed" if action == "delete" else "active"
    task_ids = ("goal",) if action == "insert" else ()
    scheduler = _scheduler(owner_home, repo, lambda task_id: (SimpleNamespace(status=status, thread_id="thread"), None))
    scheduler._task_has_active_goal = lambda task_id: True
    scheduler._task_work_kind = lambda task_id: "task"
    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: SimpleNamespace(
        complete=True, task_ids=task_ids, cursor=None,
    ))
    monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", _ImmediateExecutor)

    begin_busy_timeouts = []
    short_repo = runtime._wake_reconcile_write_repo(repo)
    assert short_repo.existing_only
    transaction = short_repo.transaction

    @contextmanager
    def observe_transaction():
        with transaction() as connection:
            def execute(sql, *params):
                if sql == "BEGIN IMMEDIATE" or sql.startswith("INSERT"):
                    begin_busy_timeouts.append(connection.execute("PRAGMA busy_timeout").fetchone()[0])
                    # 即使生产忘了设置忙等，也不能让回归等默认的 30 秒。
                    connection.execute("PRAGMA busy_timeout = 0")
                return connection.execute(sql, *params)
            yield SimpleNamespace(execute=execute)

    def unbounded_upsert(**kwargs):
        pytest.fail("对账插入必须使用有界写事务")

    monkeypatch.setattr(short_repo, "transaction", observe_transaction)
    monkeypatch.setattr(runtime, "_wake_reconcile_write_repo", lambda owner_repo: short_repo)
    monkeypatch.setattr(repo, "upsert_wake", unbounded_upsert)
    scheduler._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
    writer = sqlite3.connect(repo.db_path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        scheduler._advance_wake_reconcile(now=1001.0, deadline=float("inf"))
        assert begin_busy_timeouts == [0]
        assert scheduler._wake_reconcile_job.cursor == 0
    finally:
        writer.close()

    scheduler._advance_wake_reconcile(now=1002.0, deadline=float("inf"))
    assert scheduler._wake_reconcile_job is None
    assert bool(repo.list_pending_wakes()) == (action == "insert")


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
@pytest.mark.parametrize("reason", ["source_unreadable", "source_changed"])
@pytest.mark.parametrize("gateway", [False, True], ids=["direct", "gateway"])
def test_incomplete_scan_only_inserts_positively_verified_goal_wake(tmp_path, monkeypatch, channel, reason, gateway):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    protected = dict(repo.upsert_wake(root_task_id="terminal", next_due_at=5000.0))
    statuses = {"terminal": "completed", "goal": "active", "stale": "completed"}
    scheduler = _scheduler(owner_home, repo, lambda task_id: (
        SimpleNamespace(status=statuses[task_id], thread_id="thread", input_dependency_refs=("input",)), None,
    ))
    scheduler._task_has_active_goal = lambda task_id: True
    scheduler._task_work_kind = lambda task_id: "task"
    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: SimpleNamespace(
        complete=False, task_ids=("goal", "stale"), cursor=None, stop_reason=reason,
    ))

    def no_input_reconcile(*args, **kwargs):
        pytest.fail("不完整扫描不得补排输入期限")

    monkeypatch.setattr(input_dependencies, "task_has_waiting_input", lambda *_args: False)
    monkeypatch.setattr(input_dependencies, "reconcile_input_dependencies", no_input_reconcile)
    if gateway:
        monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", _ImmediateExecutor)
        scheduler._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
        scheduler._advance_wake_reconcile(now=1001.0, deadline=float("inf"))
    else:
        scheduler._reconcile_wake_queue(now=1000.0)

    assert repo.read_runtime_wake(protected["wake_id"]) == protected
    rows = {row["root_task_id"]: row for row in repo.list_pending_wakes()}
    assert set(rows) == {"terminal", "goal"}
    assert rows["goal"]["kind"] == "goal_tick"


@pytest.mark.parametrize("channel", ["local/main", "feishu/tenant-user"])
@pytest.mark.parametrize("initial", [None, "active"])
def test_goal_reconcile_rechecks_link_inside_transition_guard(tmp_path, monkeypatch, channel, initial):
    owner_home = tmp_path / Path(channel)
    repo = RuntimeRepository(owner_home / "runtime.db")
    guarded = False
    status = initial

    def load_report(task_id):
        return (SimpleNamespace(status=status, thread_id="thread") if status else None), None

    @contextmanager
    def transition_guard(task_id, *, blocking):
        nonlocal status, guarded
        guarded = True
        if initial == "active":
            status = "completed"
        yield

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: SimpleNamespace(
        complete=True, task_ids=("goal",), cursor=None,
    ))
    scheduler = _scheduler(owner_home, repo, load_report)
    scheduler.runtime.agent.conversation_store.tasks.transition_guard = transition_guard
    scheduler._task_has_active_goal = lambda task_id: True
    scheduler._task_work_kind = lambda task_id: "task"
    scheduler._reconcile_wake_queue(now=1000.0)

    assert guarded
    assert bool(repo.list_pending_wakes()) == (initial is None)
