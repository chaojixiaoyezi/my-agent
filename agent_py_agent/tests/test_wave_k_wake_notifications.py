"""在实际 SQLite 和 Gateway 提示线程上验证提交后的并发与旧库查找合同。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.owner_activity_index import next_hint_revision
from agent_py_agent.agent.runtime_db.input_lifecycle import runtime_wake_ready_at
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli.gateway_loops import _OwnerWakeHints
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for

_OWNERS = (("local", "main", "main"), ("feishu", "user", "alice"))


def _sources(tmp_path):
    context, _, _ = context_for(tmp_path, owner_maintenance_scan_interval_seconds=60)
    homes = (tmp_path / "owners/local/main", tmp_path / "owners/providers/feishu/users/alice")
    repos = [RuntimeRepository(home / "runtime.db") for home in homes]
    return context, dict(zip(_OWNERS, repos, strict=True))


@pytest.mark.parametrize("blocked,healthy", [_OWNERS, _OWNERS[::-1]], ids=["tui-read", "feishu-read"])
def test_runtime_notice_coalescing_never_delays_other_commits(tmp_path, monkeypatch, blocked, healthy):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    entered, release, published = threading.Event(), threading.Event(), threading.Event()
    paths, publications = [], []
    original = RuntimeRepository.runtime_wake_page
    original_publish = hints.index.note_deadline

    def hold_first_read(self, **kwargs):
        assert threading.current_thread().name == "gateway-runtime-projection"
        assert self.read_only and self.existing_only and kwargs["deadline"] > time.monotonic()
        result = original(self, **kwargs)
        paths.append(self.db_path)
        if len(paths) == 1:
            entered.set()
            assert release.wait(5)
        return result

    def publish(owner, kind, due, **kwargs):
        result = original_publish(owner, kind, due, **kwargs)
        publications.append((owner, due))
        if len(publications) == 2:
            published.set()
        return result

    monkeypatch.setattr(RuntimeRepository, "runtime_wake_page", hold_first_read)
    monkeypatch.setattr(hints.index, "note_deadline", publish)
    due = time.time() + 600
    hints.start()
    try:
        repos[blocked].upsert_wake(root_task_id="blocked", next_due_at=due)
        assert entered.wait(3)
        with ThreadPoolExecutor(max_workers=1) as pool:
            def writes():
                for delta in (20, 40, 60):
                    repos[blocked].upsert_wake(root_task_id="blocked", next_due_at=due + delta)
                return repos[healthy].upsert_wake(root_task_id="healthy", next_due_at=due + 80)

            try:
                assert pool.submit(writes).result(2)["next_due_at"] == due + 80
                assert not publications
            finally:
                release.set()
        assert published.wait(3)
        assert paths == [repos[blocked].db_path, repos[blocked].db_path, repos[healthy].db_path]
        assert publications == [(blocked, due + 60), (healthy, due + 80)]
        assert hints.index.row(blocked)["next_wake_at"] == due + 60
        assert hints.index.row(healthy)["next_wake_at"] == due + 80
    finally:
        release.set()
        hints.close()
    assert not hints._runtime_work_thread.is_alive()


@pytest.mark.parametrize("owner", _OWNERS, ids=["tui", "feishu"])
def test_forget_owner_cannot_resurrect_an_inflight_deadline(tmp_path, monkeypatch, owner):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = hints.index.note_deadline

    def pause_publish(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(hints.index, "note_deadline", pause_publish)
    hints.start()
    try:
        repos[owner].upsert_wake(root_task_id="retired", next_due_at=time.time() + 600)
        assert entered.wait(3)
        hints.forget_owner(owner)
        hints.index.forget_owner(owner)
        release.set()
        assert finished.wait(3)
        assert hints.index.row(owner) is None
        with hints.timer._condition:
            assert (owner, "runtime_wake") not in hints.timer._heap
    finally:
        release.set()
        hints.close()


@pytest.mark.parametrize("forgotten,remaining", [_OWNERS, _OWNERS[::-1]], ids=["tui-forget", "feishu-forget"])
def test_forget_between_event_and_pop_keeps_projection_worker_running(tmp_path, monkeypatch, forgotten, remaining):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    entered, release, next_wait, published = (threading.Event() for _ in range(4))
    original_wait = hints._runtime_work_event.wait
    original_note = hints.index.note_deadline

    def pause_wait():
        if entered.is_set():
            next_wait.set()
            return original_wait()
        assert original_wait(5)
        entered.set()
        assert release.wait(5)
        return True

    def publish(owner, kind, due, **kwargs):
        result = original_note(owner, kind, due, **kwargs)
        if owner == remaining:
            published.set()
        return result

    monkeypatch.setattr(hints._runtime_work_event, "wait", pause_wait)
    monkeypatch.setattr(hints.index, "note_deadline", publish)
    repos[forgotten].upsert_wake(root_task_id="forgotten", next_due_at=time.time() + 600)
    hints.start()
    try:
        assert entered.wait(3)
        hints.forget_owner(forgotten)
        release.set()
        assert next_wait.wait(3)
        repos[remaining].upsert_wake(root_task_id="remaining", next_due_at=time.time() + 600)
        assert published.wait(3)
        assert hints.index.row(forgotten) is None
    finally:
        release.set()
        hints.close()


@pytest.mark.parametrize("committed,bootstrap", [_OWNERS, _OWNERS[::-1]], ids=["tui-commit", "feishu-commit"])
def test_bootstrap_does_not_displace_committed_notification(tmp_path, committed, bootstrap):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    hints._due_work_limit = 1
    try:
        repos[committed].upsert_wake(root_task_id="committed", next_due_at=time.time() + 600)
        hints._enqueue_runtime_notice(bootstrap, repos[bootstrap].db_path, next_hint_revision(), changed=False)
        assert tuple(hints._runtime_notices) == (committed,)
        assert not hints._runtime_discovered
        assert not hints.events["runtime_wake"].is_set()

        repos[bootstrap].upsert_wake(root_task_id="overflow", next_due_at=time.time() + 900)
        assert tuple(hints._runtime_notices) == (bootstrap,)
        assert hints.events["runtime_wake"].is_set()
        assert repos[committed].next_runtime_wake()["root_task_id"] == "committed"
    finally:
        hints.close()


@pytest.mark.parametrize("owner", _OWNERS, ids=["tui", "feishu"])
def test_bootstrap_clears_a_stale_persisted_deadline(tmp_path, monkeypatch, owner):
    context, repos = _sources(tmp_path)
    hints = _OwnerWakeHints(context)
    finished = threading.Event()
    original = hints.index.note_deadline
    original(owner, "runtime_wake", time.time() + 600, revision=next_hint_revision())

    def publish(*args, **kwargs):
        result = original(*args, **kwargs)
        finished.set()
        return result

    monkeypatch.setattr(hints.index, "note_deadline", publish)
    hints._enqueue_runtime_notice(owner, repos[owner].db_path, next_hint_revision(), changed=False)
    hints.start()
    try:
        assert finished.wait(3)
        assert hints.index.row(owner)["next_wake_at"] is None
    finally:
        hints.close()


@pytest.mark.parametrize("owner", _OWNERS, ids=["tui", "feishu"])
def test_legacy_index_pages_advance_across_skew_and_equal_deadlines(tmp_path, owner):
    _, repos = _sources(tmp_path)
    writer = repos[owner]
    old_schema_reader = RuntimeRepository(writer.db_path, read_only=True, existing_only=True)
    with writer.transaction() as conn:
        conn.execute(
            "INSERT INTO wake_queue(wake_id, root_task_id, next_due_at, retry_after, created_at, updated_at) "
            "WITH RECURSIVE items(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM items WHERE n<16384) "
            "SELECT printf('backed-%05d',n), printf('task-%05d',n), 100, 10000, 100, 100 FROM items"
        )
        conn.execute(
            "INSERT INTO wake_queue(wake_id, root_task_id, next_due_at, created_at, updated_at) "
            "WITH RECURSIVE items(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM items WHERE n<16384) "
            "SELECT printf('ready-%05d',n), printf('task-%05d',n), 200, 100, 100 FROM items"
        )

    cursor = None
    for page in range(100):
        row, cursor = old_schema_reader.runtime_wake_page(cursor=cursor, deadline=time.monotonic() + 1)
        if cursor is None:
            break
    assert 1 < page < 99 and cursor is None
    assert runtime_wake_ready_at(row) == 200
    assert old_schema_reader.next_runtime_wake()["wake_id"] == row["wake_id"]
    assert old_schema_reader.runtime_wake_deadline_for_discovery(now=201, deadline=time.monotonic() + 1) == 201

    with writer.transaction() as conn:
        conn.execute("UPDATE wake_queue SET next_due_at=300 WHERE wake_id LIKE 'backed-%' AND wake_id!='backed-00001'")
    row, cursor = old_schema_reader.runtime_wake_page(deadline=time.monotonic() + 1)
    assert cursor is None and runtime_wake_ready_at(row) == 200


@pytest.mark.parametrize("owner", _OWNERS, ids=["tui", "feishu"])
def test_discovery_rechecks_worker_candidate_by_primary_key_under_read_budget(tmp_path, monkeypatch, owner):
    context, repos = _sources(tmp_path)
    repo = repos[owner]
    due = time.time() - 1
    with repo.transaction() as connection:
        connection.executemany(
            """INSERT INTO wake_queue
            (wake_id, root_task_id, next_due_at, retry_after, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            [(f"older-{n}", f"older-task-{n}", due - 120, due + 900, due - 180, due - 180)
             for n in range(1024)],
        )

    hints = _OwnerWakeHints(context)
    published = threading.Event()
    publish = hints.index.note_deadline

    def confirm(*args, **kwargs):
        result = publish(*args, **kwargs)
        published.set()
        return result

    monkeypatch.setattr(hints.index, "note_deadline", confirm)
    hints.start()
    try:
        candidate = repo.upsert_wake(root_task_id="due", kind="task_input_deadline", next_due_at=due)
        assert published.wait(3)
        assert hints.index.row(owner)["next_wake_at"] == due
    finally:
        hints.close()

    snapshot = RuntimeRepository._runtime_read_snapshot

    @contextmanager
    def short_snapshot(self, **kwargs):
        with snapshot(self, **kwargs) as connection:
            steps = iter(range(256))
            connection.set_progress_handler(lambda: next(steps, None) is None, 1)
            try:
                yield connection
            finally:
                connection.set_progress_handler(None, 0)

    monkeypatch.setattr(RuntimeRepository, "_runtime_read_snapshot", short_snapshot)
    home = repo.db_path.parent
    assert owner_wake_discovery._owner_runtime_wake_due(home, None) is True

    # 旧写端不会主动刷新提示。候选必须按原主键确认仍可消费。
    with repo.transaction() as connection:
        connection.execute("UPDATE wake_queue SET status='woke' WHERE wake_id=?", (candidate["wake_id"],))
    assert owner_wake_discovery._owner_runtime_wake_due(home, None) is None
