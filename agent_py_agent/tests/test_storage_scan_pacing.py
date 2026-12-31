"""引用清点要分很多小片：做不完要接着做，不能越等越久；有人说话要让开；大账号不能让别人干等。

一直有监控在跑的账号，记录时刻在变，清点可能永远算不了数：切换不能等它，也不能为它白转。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_shutdown
from agent_py_agent.agent.local_storage import LocalStore, short_body_inventory
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_state as state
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


# 函数用途: 起一个维护器并走完第一拍：第一拍只切换这个库，清点从第二拍开始。
def _switched(home):
    runner = activation.Activation(home)
    runner.tick()
    assert state.domain_moved_exact(home / "owners" / MAIN, SHORT)
    return runner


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
    runner = _switched(home)
    assert not calls and path.exists()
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
    runner = _switched(home)
    runner.tick()
    assert calls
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
    _switched(home).tick()
    assert len(calls) == 4


def test_a_stopping_gateway_ends_the_scan(home, monkeypatch):  # noqa: F811
    root = home / "owners" / MAIN
    _, path, _ = _store(root, "one")
    _threads(root, 12)
    calls = _tiny_slices(monkeypatch)

    def closed():
        raise background_shutdown.BackgroundAdmissionClosed("网关正在停")

    monkeypatch.setattr(background_shutdown, "check_maintenance_admission", closed)
    _switched(home).tick()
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
    runner = _switched(home)
    runner.tick()
    with control.snapshot(home) as db:
        path = db.execute("PRAGMA database_list").fetchone()[2]
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM queue")
        db.execute("INSERT OR REPLACE INTO owner_rechecks VALUES(?,?,?,?)", (MAIN, time.time() - 1, 1920, "{}"))
    runner = activation.Activation(home)
    runner.tick()
    assert _waiting(home) == ([MAIN], [])


# 函数用途: 账本里这一户的四行状态中，本地短正文那一行。
def _line(home):
    return control.status(home, owner=MAIN)["domains"][SHORT.name]


def _real_threads(root, count):
    folder = root / "conversations/threads"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    old = time.time() - 3600
    paths = []
    for n in range(count):
        path = folder / f"thread-{n:016x}.json"
        path.write_text(json.dumps({"thread_id": path.stem}), encoding="utf-8")
        os.utime(path, (old, old))
        paths.append(path)
    os.utime(folder, (old, old))
    return paths


# 函数用途: 每分钟跑的监控：一圈清点要分好几片，片与片之间有一条会话记录又存了一次。返回做过的片数和开关。
def _busy_monitor(root, monkeypatch, *, entries):
    threads = _real_threads(root, 6)
    calls, busy = [], [True]
    real = bodies.current_retention_pins

    def while_it_runs(*args, **kwargs):
        calls.append(1)
        if busy[0]:
            threads[-1].write_text(json.dumps({"thread_id": threads[-1].stem, "title": str(len(calls))}), encoding="utf-8")
            kwargs["scan_budget"] = RetentionScanBudget(entries, 1 << 20, time.monotonic() + 60)
        return real(*args, **kwargs)

    monkeypatch.setattr(bodies, "current_retention_pins", while_it_runs)
    return calls, busy


# 函数用途: 让排到以后的那一次马上到点，等于时间过去了；返回账本里记着的等待秒数。
def _time_passes(home):
    with control.snapshot(home) as db:
        ledger = db.execute("PRAGMA database_list").fetchone()[2]
    with sqlite3.connect(ledger) as db:
        waits = [delay for delay, in db.execute("SELECT delay FROM owner_rechecks WHERE due IS NOT NULL")]
        db.execute("UPDATE owner_rechecks SET due=? WHERE due IS NOT NULL", (time.time() - 1,))
    return waits


def test_a_person_whose_records_always_change_is_switched_and_not_scanned_for_nothing(home, monkeypatch):  # noqa: F811
    root = home / "owners" / MAIN
    store, path, key = _store(root, "one")
    calls, busy = _busy_monitor(root, monkeypatch, entries=1)
    runner = _switched(home)
    for _ in range(40):
        runner.tick()
        if _waiting(home)[1]:
            break
    # 清点完一圈还是有东西在变：排到以后再来，期间不再转；旧正文一个没动，读得出来。
    queued, later = _waiting(home)
    assert not queued and [owner for owner, _, _ in later] == [MAIN] and later[0][2] >= 60
    assert (_line(home)["state"], _line(home)["reason"]) == ("activated", "MEMORY_RETENTION_PIN_SOURCE_CHANGED")
    before = len(calls)
    for _ in range(5):
        runner.tick()
    assert len(calls) == before and path.exists() and store.get_record(key).content == "合成短文"

    # 监控停了：到点接着来，自己做完。（刚写过的文件要放几秒才算稳定，这里不真等。）
    busy[0] = False
    monkeypatch.setattr(retention_scan, "_PIN_UNIT_HOT_QUIET_SECONDS", 0)
    monkeypatch.setattr(retention_scan.reference_pins, "CACHE_TRUST_AGE_SECONDS", 0)
    for _ in range(20):
        _time_passes(home)
        runner = activation.Activation(home)
        runner.tick()
        if _line(home)["reason"] == "ready":
            break
    assert _line(home)["reason"] == "ready" and not path.exists()
    assert store.get_record(key).content == "合成短文"


def test_a_count_in_other_hands_is_not_taken_for_a_wasted_round(home, monkeypatch):  # noqa: F811
    """每日维护正拿着同一份清点：这一拍只是没轮到，不能当成“又白做了一圈”再往后推。"""
    root = home / "owners" / MAIN
    _store(root, "one")
    _busy_monitor(root, monkeypatch, entries=1)
    runner = _switched(home)
    for _ in range(20):
        runner.tick()
        if _line(home)["reason"] == "MEMORY_RETENTION_PIN_SOURCE_CHANGED":
            break
    with retention_scan._active_pin_projection(root).lock:
        runner.tick()
    assert _line(home)["reason"] == "references_pending" and _waiting(home) == ([MAIN], [])


def test_the_wait_grows_although_one_round_takes_many_beats(home, monkeypatch):  # noqa: F811
    """大账号的一圈清点要跨很多拍。中间那几拍不能把“上一圈白做”的记录清掉，否则一圈接一圈永远不歇。"""
    root = home / "owners" / MAIN
    _store(root, "one")
    monkeypatch.setattr(bodies, "_PIN_SCAN_SECONDS", 0)
    calls, _ = _busy_monitor(root, monkeypatch, entries=4)
    runner = _switched(home)
    waits, beats = [], []
    for _ in range(400):
        before = len(calls)
        runner.tick()
        if len(calls) > before:
            beats.append(_line(home)["reason"])
        if waited := _time_passes(home):
            waits += waited
            runner = activation.Activation(home)
        if len(waits) == 3:
            break
    assert waits == [60, 120, 240]
    # 一圈确实跨了好几拍，这几拍都没有多等。
    assert beats.count("references_pending") > 2 * beats.count("MEMORY_RETENTION_PIN_SOURCE_CHANGED")


def test_the_switch_of_a_big_old_store_does_not_read_every_record(tmp_path):
    """旧版留下几十万条记录、还没有库内正文：切换那一下占着写锁，不能把整张记录表读一遍。"""
    store = LocalStore(tmp_path / "local_store/local.db")
    count = 3000
    kept = store.upsert_record(source_type="gateway_request", source_id="kept", title="一条", content="库内短文")
    steps = [0]

    def tick():
        steps[0] += 1

    with store._connection() as conn:
        conn.executemany(
            "INSERT INTO records(id,source_type,source_id,title,content_hash,content_path,content_preview,metadata_json,"
            "visibility,created_at,updated_at) VALUES(?,'gateway_request',?,'旧','h',?,'旧','{}','private',1,1)",
            [(f"old-{n}", f"old-{n}", f"files/old-{n}.txt") for n in range(count)])
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        cursor = {"epoch": "e", "pending": None}
        conn.set_progress_handler(tick, 1)
        short_body_inventory.start(conn, cursor)
        conn.set_progress_handler(None, 0)
        listed = [row[0] for row in conn.execute(
            "SELECT r.id FROM maintenance_short_bodies m JOIN records r ON r.rowid=m.rid")]
        conn.rollback()
    assert listed == [kept.id] and cursor["entries"] == 1
    assert steps[0] < count
