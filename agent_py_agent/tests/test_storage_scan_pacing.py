"""引用清点要分很多小片：做不完要接着做，不能越等越久；有人说话要让开；大账号不能让别人干等。"""
from __future__ import annotations

import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_shutdown
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_migration
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_storage_enabled import MAIN, SHORT, _seed, _store
from agent_py_agent.tests.test_storage_enabled import home as home  # noqa: F401 - 夹具


# 函数用途: 一次下一拍要做的事：谁在排队，谁被安排到以后。
def _waiting(home):
    with control.snapshot(home) as db:
        queued = [owner for owner, in db.execute("SELECT owner FROM queue ORDER BY rowid")]
        later = db.execute("SELECT owner,due,delay FROM owner_rechecks WHERE due IS NOT NULL").fetchall()
    return queued, later


# 函数用途: 清点一片只看一个条目，数一共做了多少片。
def _tiny_slices(monkeypatch):
    calls = []
    real = bodies.current_retention_pins

    def counted(*args, **kwargs):
        calls.append(time.monotonic())
        kwargs["scan_budget"] = RetentionScanBudget(1, 1 << 20, time.monotonic() + 60)
        return real(*args, **kwargs)

    monkeypatch.setattr(bodies, "current_retention_pins", counted)
    return calls


def _threads(root, count):
    folder = root / "conversations/threads"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for n in range(count):
        (folder / f"thread-{n:016x}.json").write_text("{}", encoding="utf-8")


def test_a_scan_of_many_slices_is_done_in_one_beat_when_nobody_talks(home, monkeypatch):  # noqa: F811
    root = home / "owners" / MAIN
    _, path, _ = _store(root, "one")
    _threads(root, 12)
    calls = _tiny_slices(monkeypatch)
    runner = activation.Activation(home)
    runner.tick()
    assert len(calls) > 12
    assert control.status(home, owner=MAIN)["domains"][SHORT.name]["reason"] != "references_pending"


def test_an_unfinished_scan_goes_on_in_the_next_beat_and_never_waits_longer(home, monkeypatch):  # noqa: F811
    root = home / "owners" / MAIN
    _store(root, "one")
    _threads(root, 12)
    calls = _tiny_slices(monkeypatch)
    # 一直有人在说话：每拍只做一片，但拍拍都接着做。
    monkeypatch.setattr(bodies, "idle_foreground_window", lambda: None)
    runner = activation.Activation(home)
    for _ in range(9):
        before = len(calls)
        runner.tick()
        # 发现新用户的那几拍轮不到它；轮到的每一拍恰好一片。
        assert len(calls) - before <= 1
        assert control.status(home, owner=MAIN)["domains"][SHORT.name]["reason"] == "references_pending"
        assert _waiting(home) == ([MAIN], []) and not runner.idle
    assert len(calls) >= 7


def test_a_question_ends_the_scan_of_this_beat(home, monkeypatch):  # noqa: F811
    root = home / "owners" / MAIN
    _store(root, "one")
    _threads(root, 12)
    calls = _tiny_slices(monkeypatch)
    real = bodies.current_retention_pins
    monkeypatch.setitem(storage_migration._FOREGROUND, "arrivals", storage_migration._FOREGROUND["arrivals"])

    def someone_asks(*args, **kwargs):
        if len(calls) == 3:
            storage_migration._FOREGROUND["arrivals"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(bodies, "current_retention_pins", someone_asks)
    activation.Activation(home).tick()
    assert len(calls) == 4


def test_a_stopping_gateway_ends_the_scan(home, monkeypatch):  # noqa: F811
    root = home / "owners" / MAIN
    _, path, _ = _store(root, "one")
    _threads(root, 12)
    calls = _tiny_slices(monkeypatch)

    def closed():
        raise background_shutdown.BackgroundAdmissionClosed("网关正在停")

    monkeypatch.setattr(background_shutdown, "check_maintenance_admission", closed)
    activation.Activation(home).tick()
    assert len(calls) == 1 and path.exists()
    assert control.status(home, owner=MAIN)["domains"][SHORT.name]["reason"] == "LOCAL_STORE_ACTIVATION_RETRY"


@pytest.mark.parametrize("people", [3])
def test_a_big_person_does_not_keep_the_others_waiting(home, monkeypatch, people):  # noqa: F811
    names = [f"providers/feishu/users/ou_scan_{n}" for n in range(people)]
    for n in range(people):
        _seed(ensure_owner_home(home, OwnerIdentity.provider_user("feishu", f"ou_scan_{n}")).home_dir)
    clock = SimpleNamespace(now=time.time())
    monkeypatch.setattr(activation, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))
    visits = []

    def visit(root, proofs, deadline, layout, details, plans, *args, **kwargs):
        owner = root.relative_to(home / "owners").as_posix()
        if owner == MAIN:
            details[SHORT.name] = "ready"
            return "ready"
        visits.append(owner)
        clock.now += 2  # 每个人的清点都把这一拍的时间用完
        details[SHORT.name] = "references_pending"
        return "references_pending"

    monkeypatch.setattr(activation, "_activate", visit)
    monkeypatch.setattr(activation, "_raised", lambda root: True)
    runner = activation.Activation(home)
    while len(visits) < 3 * people:
        before = len(visits)
        runner.tick()
        clock.now += 60
        assert len(visits) - before <= 1
    assert visits == sorted(names) * 3


def test_old_ledgers_with_a_booked_wait_are_taken_up_at_their_time(home, monkeypatch):  # noqa: F811
    """线上版留下的账里，“清点未完”已经被排到一小时以后：到点照常接着做，不再排得更远。"""
    root = home / "owners" / MAIN
    _store(root, "one")
    _threads(root, 12)
    _tiny_slices(monkeypatch)
    monkeypatch.setattr(bodies, "idle_foreground_window", lambda: None)
    runner = activation.Activation(home)
    runner.tick()
    with control.snapshot(home) as db:
        path = db.execute("PRAGMA database_list").fetchone()[2]
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM queue")
        db.execute("INSERT OR REPLACE INTO owner_rechecks VALUES(?,?,?,?)", (MAIN, time.time() - 1, 1920, "{}"))
    runner = activation.Activation(home)
    runner.tick()
    assert _waiting(home) == ([MAIN], [])
