"""没人用的时候，后台几条线不再反复读文件：状态页没人看就歇下，提示和主身份的维护凭文件没动过放过；一有动静照旧。"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent.common import cache_freshness, settled_files
from agent_py_agent.agent.gateway_parts import queue_service, status_publication
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.status_publication import GatewayStatusPublisher
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations, _runtime_wake
from agent_py_agent.tests.test_quiet_owner_probe import rig as rig
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for

KEPT_VIEW = False  # 要看的正是库文件本身有没有被打开
BASE = pytest.mark.parametrize("rig", ("main",), indirect=True)
RIG = pytest.mark.parametrize("rig", ("main", "user"), ids=("local-main", "feishu"), indirect=True)
BASE_KEY = ("local", "main", "main")


@pytest.fixture
def publisher(monkeypatch):
    monkeypatch.setattr(status_publication, "READ_VIEW_IDLE_WAKE_SECONDS", 0.05)
    monkeypatch.setattr(status_publication, "READ_VIEW_WRITE_WAIT_SECONDS", 0.5)
    taken, gate = [], threading.Event()
    gate.set()

    def collect():
        taken.append(time.monotonic())
        gate.wait(20)
        return {"status": "running", "requests": {}, "read_views": {}}

    made = GatewayStatusPublisher(collect, 0.01)
    made.start()
    yield made, taken, gate
    gate.set()
    made.stop()
    made.join(5)


def _resting(made):
    until = time.monotonic() + 5
    while made._fresh.is_set():
        assert time.monotonic() < until, "nobody looks and it is still collecting"
        time.sleep(0.01)


def test_the_status_rests_while_nobody_looks_and_the_next_reader_gets_a_new_one(publisher):
    made, taken, _gate = publisher
    _resting(made)
    before, version = len(taken), made.current.version
    time.sleep(0.2)
    assert len(taken) == before
    assert made.read().version > version and len(taken) > before


def test_a_collector_that_hangs_does_not_hold_up_every_reader(publisher):
    made, _taken, gate = publisher
    _resting(made)
    gate.clear()
    started = time.monotonic()
    old = made.read()
    first = time.monotonic() - started
    assert made.read() is old and made.read() is old
    assert first >= 0.4 and time.monotonic() - started - first < 0.3
    gate.set()


def _wake_look(hints, key, path):
    revision = activity.next_hint_revision()
    hints._runtime_notice_inflight = (key, revision)
    try:
        assert hints._refresh_runtime(key, loops._RuntimeWakeNotice(path, revision), False, 1) is None
    finally:
        hints._runtime_notice_inflight = None


@RIG
def test_nothing_to_wake_holds_until_the_database_of_this_person_moves(rig, monkeypatch):
    path = rig.home / "runtime.db"
    # 这个用例测已经放稳的库，同一时间刻度的写入另测。
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _changed: True)
    _wake_look(rig.hints, rig.key, path)
    rig.hints.index.note_facts(("feishu", "user", "somebody-else"), False, False, revision=activity.next_hint_revision())
    _, seen = _file_operations(monkeypatch, lambda: _wake_look(rig.hints, rig.key, path))
    assert not (seen["connect"] or seen["open"])
    _runtime_wake(rig)
    _, seen = _file_operations(monkeypatch, lambda: _wake_look(rig.hints, rig.key, path))
    assert seen["connect"]


@BASE
def test_the_base_owner_is_left_alone_while_the_files_of_its_deadline_do_not_move(rig, monkeypatch):
    def ask(after=61.0):
        rig.shift += after
        return rig.hints.base_untouched(time.time() + rig.shift)

    def maintained():
        rig.hints.note_maintenance(BASE_KEY, rig.home)
        rig.hints._armed[BASE_KEY, "maintenance"] = time.time() + 3 * 86400

    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda _changed: True)
    maintained()
    answer, seen = _file_operations(monkeypatch, ask)
    assert answer and not (seen["connect"] or seen["open"] or seen["scandir"])
    _runtime_wake(rig)
    assert ask()  # 被唤醒、被提问都不改维护期限
    (rig.home / "retention.json").write_text("{}", encoding="utf-8")
    assert not ask()
    maintained()
    assert ask()
    rig.hints._armed[BASE_KEY, "maintenance"] = time.time() + rig.shift
    assert not ask()  # 到期了


def test_a_busy_gateway_database_delays_a_wake_hint_and_never_drops_it(tmp_path, monkeypatch, caplog):
    """别人正往网关的库里写，比提示肯等的时间长：提示晚一点登记，不丢给一分钟一次的兜底扫描。"""
    context, _, _ = context_for(tmp_path, owner_maintenance_scan_interval_seconds=60)
    gateway = gateway_paths_from_root(tmp_path / "owners/local/main/workspace/runtime/services/gateway")
    queue_service.ensure_gateway_folders(gateway)
    kept_files.enable_gateway_on_startup(gateway.root)
    context.paths = gateway
    owner, due = ("feishu", "user", "ou_wake_busy_fixture"), time.time() + 60
    repo = RuntimeRepository(tmp_path / "owners/providers/feishu/users" / owner[2] / "runtime.db")
    hints = loops._OwnerWakeHints(context)
    asked, note = threading.Semaphore(0), hints.index.note_deadline

    def ask(*args, **kwargs):
        asked.release()
        return note(*args, **kwargs)

    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(hints.index, "note_deadline", ask)
    try:
        with caplog.at_level("WARNING"):
            with kept_files.transaction(gateway.root, scope="gateway", durable=False):
                repo.upsert_wake(root_task_id="wake-busy-fixture", next_due_at=due)
                hints.start()
                assert asked.acquire(timeout=20) and asked.acquire(timeout=20)  # 第一次没等到，还在接着登记
            until = time.monotonic() + 20
            while (row := hints.index.row(owner)) is None or row.get("next_wake_at") != due:
                assert time.monotonic() < until, "the hint was dropped"
                time.sleep(0.02)
        assert not [r for r in caplog.records if "RUNTIME_WAKE_NOTICE_REFRESH_FAILED" in r.getMessage()]
    finally:
        hints.close()
