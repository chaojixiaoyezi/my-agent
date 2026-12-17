"""只用合成库：单点失败不是退源授权，也不应丢掉剩下的任务。"""
from __future__ import annotations

import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.local_storage import records
from agent_py_agent.agent.local_storage.schema import _write_local_state
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store import retention_scan_budget
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_storage_enabled import MAIN, SHORT, _finish, _seed, _store
from agent_py_agent.tests.test_storage_enabled import home as home

HELD = "LOCAL_STORE_ACTIVATION_HELD"
RETRY = "LOCAL_STORE_ACTIVATION_RETRY"


def _queue(home):
    with control.snapshot(home) as conn:
        return conn.execute("SELECT 1 FROM queue WHERE owner=?", (MAIN,)).fetchone()


def _status(home):
    return control.status(home)["domains"][SHORT.name]


def _broken(store, enabled):
    with store._connection() as db:
        if enabled:
            _write_local_state(db, records.SHORT_BODY_CURSOR, '{"synthetic-private-value":')
        else:
            db.execute("DELETE FROM metadata WHERE key=?", (records.SHORT_BODY_CURSOR,))
        db.commit()


def _advance_to_recheck(home, runner, monkeypatch):
    with control.snapshot(home) as db:
        row = db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (MAIN,)).fetchone()
    assert row is not None
    due, delay = row
    assert delay == 60 and runner.idle and not _queue(home)
    clock = SimpleNamespace(now=due - 1, monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr(activation, "time", clock)
    assert runner.idle
    clock.now = due
    assert not runner.idle
    return clock


def _finish_after_rechecks(home, runner, clock):
    # 工作区本身也按访问次数退避；外层空闲不等于该工作区已经修复。
    deadline = clock.now + 3600
    for _ in range(66):
        runner.tick()
        if not runner.idle:
            continue
        if _status(home)["reason"] == "ready":
            return
        with control.snapshot(home) as db:
            row = db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (MAIN,)).fetchone()
        assert row is not None and _status(home)["reason"] in control.RECHECK | control.RETRY
        due, delay = row
        assert 60 <= delay <= 3600 and due == clock.now + delay
        assert due <= deadline, (due - deadline + 3600, _status(home)["reason"])
        clock.now = due - 1
        assert runner.idle
        clock.now = due
        assert not runner.idle
    pytest.fail("工作区到期复查后仍未恢复")


def test_one_unreadable_cursor_is_held_rechecked_and_resumes(home, caplog, monkeypatch):
    root = home / "owners" / MAIN
    failing, original, _ = _store(root, "damaged")
    _broken(failing, True)
    good = [_store(root, f"healthy-{n}")[1] for n in range(4)]
    peer = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", "example"))
    _seed(peer.home_dir)
    _, other, _ = _store(peer.home_dir, "other")
    runner = activation.Activation(home)
    with caplog.at_level(logging.INFO, logger=bodies.__name__):
        for _ in range(16):
            runner.tick()
    result = _status(home)
    clock = _advance_to_recheck(home, runner, monkeypatch)
    assert result["reason"] == HELD and result["state"] == "dormant" and HELD not in control.RETRY
    assert original.is_file() and not any(path.exists() for path in [*good, other])
    assert control.status(home)["counts"]["feishu"]["activated"] == 1
    diagnostics = " ".join(r.getMessage() for r in caplog.records if r.name == bodies.__name__)
    assert 2 <= diagnostics.count("JSONDecodeError@") < 8
    assert "synthetic-private-value" not in diagnostics and str(root) not in diagnostics
    _broken(failing, False)
    _finish_after_rechecks(home, runner, clock)
    assert runner.idle and not _queue(home) and not original.exists()
    assert _status(home)["reason"] == "ready"


def test_bind_problem_cannot_starve_sibling_after_restart(home, monkeypatch, caplog):
    root = home / "owners" / MAIN
    broken, original, _ = _store(root, "first")
    good = _store(root, "second")[1]
    bind = bodies._bind
    attempts = []

    def unavailable(owner, store, epoch):
        if store.db_path == broken.db_path:
            attempts.append(1)
            raise ValueError("synthetic-private-value")
        return bind(owner, store, epoch)

    runner = activation.Activation(home)
    with monkeypatch.context() as patch, caplog.at_level(logging.INFO, logger=bodies.__name__):
        patch.setattr(bodies, "_bind", unavailable)
        for _ in range(18):
            runner.tick()
    assert not good.exists() and original.exists(), _status(home)
    clock = _advance_to_recheck(home, runner, monkeypatch)
    assert _status(home)["reason"] == HELD and 2 <= len(attempts) < 8
    assert "ValueError@test_storage_activation_heal.py:" in caplog.text
    assert "synthetic-private-value" not in caplog.text
    _finish_after_rechecks(home, activation.Activation(home), clock)
    assert not original.exists() and _status(home)["reason"] == "ready"


@pytest.mark.parametrize("case", ["busy", "locked", "read", "interrupted", "sql_interrupt"])
def test_transient_bind_takes_a_fresh_pass(home, monkeypatch, case):
    root = home / "owners" / MAIN
    _, original, _ = _store(root, "temporary")
    bind = bodies._bind
    attempts = []

    def once(*args):
        attempts.append(1)
        if len(attempts) > 1:
            return bind(*args)
        if case == "read":
            raise ProjectionReadUnavailableError("example", retryable=True)
        if case == "interrupted":
            raise InterruptedError
        error = sqlite3.OperationalError("example")
        error.sqlite_errorcode = {"busy": sqlite3.SQLITE_BUSY, "locked": sqlite3.SQLITE_LOCKED,
                                  "sql_interrupt": sqlite3.SQLITE_INTERRUPT}[case]
        raise error

    monkeypatch.setattr(bodies, "_bind", once)
    runner = activation.Activation(home)
    # 首拍要抵达绑定故障点。只固定这拍的引用片时钟，后续重试仍用真实时钟。
    with monkeypatch.context() as first:
        now = time.monotonic()
        first.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now))
        runner.tick()
    assert len(attempts) == 1 and original.exists() and _queue(home), _status(home)
    assert _status(home)["reason"] == RETRY and RETRY in control.RETRY
    _finish(runner)
    assert len(attempts) >= 2 and not original.exists()


def test_incomplete_batched_sweep_needs_a_full_recheck_not_a_busy_loop(home, monkeypatch):
    root = home / "owners" / MAIN
    _, original, _ = _store(root, "recent")
    sweeps = []

    def not_cold(snapshot):
        sweeps.append(snapshot.verified_batch)
        return False

    # 只拒绝整批复用；单次核验、引用来源、来源提交扫及正文事务仍按原路径执行。
    monkeypatch.setattr(scan._PinProjection, "_batch_sweep", not_cold)
    runner = activation.Activation(home)
    for _ in range(6):
        runner.tick()
        if sweeps:
            break
    assert sweeps and original.is_file()
    _finish(runner)
    assert not original.exists()


@pytest.mark.parametrize("legacy", ["LOCAL_STORE_ACTIVATION_UNAVAILABLE", "RETIRE_MERGED_IMAGE_UNVERIFIED"])
def test_old_main_drop_is_rescheduled_once_without_an_external_notification(home, legacy):
    root = home / "owners" / MAIN
    _, original, _ = _store(root, "reschedule")
    peer = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", "example"))
    _seed(peer.home_dir)
    details = {d.name: "ready" for d in control.domains()}
    details[(SHORT if legacy.startswith("LOCAL") else core.CURSOR).name] = legacy
    with control.ledger(home) as db, db:
        control.record(db, MAIN, legacy, details)
        control.write(db, "progress", {"domains": [[d.name, d.layout_version] for d in control.domains()],
                                      "done": True, "main_checked": legacy.startswith("LOCAL"), "reason": legacy})
    _finish(activation.Activation(home))
    assert not original.exists() and _status(home)["reason"] == "ready"
    assert control.status(home)["counts"]["feishu"]["activated"] == 1
    visited = control.status(home)["cursor"]["visited"]
    _finish(activation.Activation(home))
    assert control.status(home)["cursor"]["visited"] == visited


def test_legacy_feishu_failure_off_first_page_returns_through_owner_discovery(home):
    _finish(activation.Activation(home))
    users = [ensure_owner_home(home, OwnerIdentity.provider_user("feishu", f"peer-{n}")) for n in range(18)]
    for peer in users:
        _seed(peer.home_dir)
    _finish(activation.Activation(home))  # 原发现页已结束；新户并未收到另一个通知。
    target = users[-1]
    _, original, _ = _store(target.home_dir, "recover")
    old = "LOCAL_STORE_ACTIVATION_UNAVAILABLE"
    with control.ledger(home) as db, db:
        for peer in users[:-1]:
            control.record(db, peer.owner_id, "idle", {})
        control.record(db, target.owner_id, old, {SHORT.name: old})
    runner = activation.Activation(home)
    runner.tick()
    assert not runner.idle and original.is_file()
    _finish(runner)
    assert not original.exists() and control.status(home)["counts"]["feishu"]["activated"] == len(users)
    before = control.status(home)["cursor"]["visited"]
    _finish(activation.Activation(home))
    assert control.status(home)["cursor"]["visited"] == before


@pytest.mark.parametrize("case", ["unverified", "cleanup", "unknown_sql"])
def test_unknown_or_structural_error_is_not_a_transient_retry(home, monkeypatch, case):
    def unavailable(*args):
        if case == "unverified":
            raise ProjectionReadUnavailableError("example", retryable=False)
        error = sqlite3.OperationalError("database is locked")
        if case == "cleanup":
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            error.sqlite_cleanup_error = sqlite3.DatabaseError("example")
            error.sqlite_cleanup_error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        raise error

    root = home / "owners" / MAIN
    _, original, _ = _store(root, "temporary")
    monkeypatch.setattr(bodies, "_bind", unavailable)
    # 这三种异常都在绑定时触发。只固定首拍的引用片时钟，避免核验提前到期而未走到绑定。
    with monkeypatch.context() as first:
        now = time.monotonic()
        first.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now))
        activation.Activation(home).tick()
    assert _status(home)["reason"] == HELD and _queue(home) and original.exists()
