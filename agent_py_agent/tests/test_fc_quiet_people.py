"""没动过的人：维护抽查和会话列表的维护也凭文件的时间放过他，不打开他的库；一有改动就照旧。"""
from __future__ import annotations

import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import settled_files
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_maintenance import owner_maintenance_due
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_quiet_owner_probe import (
    RIG,
    _file_operations,
    _logged_runtime_wake,
    _runtime_wake,
)
from agent_py_agent.tests.test_quiet_owner_probe import rig as rig

KEPT_VIEW = False  # 要看的正是库文件本身有没有被打开


def _settled(rig):
    return rig.hints.maintenance_settled(rig.key, rig.home, time.time() + rig.shift)


def _grown(rig):
    with open(rig.home / "quota.json", "a", encoding="utf-8") as stream:
        stream.write(" ")


def _policy(rig):
    (rig.home / "retention.json").write_text("{}", encoding="utf-8")


CHANGES = {"commit": _runtime_wake, "commit-in-the-log": _logged_runtime_wake, "new-file": _policy, "changed-in-place": _grown}


@RIG
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_maintenance_of_a_person_is_settled_until_something_moves(rig, change, monkeypatch):
    (rig.home / "quota.json").write_text("{}", encoding="utf-8")
    assert not _settled(rig)
    rig.settle("soft")
    assert not _settled(rig)  # 从没维护过，早就到期
    rig.hints._armed[rig.key, "maintenance"] = time.time() + rig.shift + 3600
    answer, seen = _file_operations(monkeypatch, lambda: _settled(rig))
    assert answer and not (seen["connect"] or seen["open"] or seen["scandir"])
    change(rig)
    assert not _settled(rig)


@RIG
def test_a_deadline_or_an_unfinished_round_is_never_settled(rig):
    rig.settle("soft")
    now = time.time() + rig.shift
    armed = rig.key, "maintenance"
    rig.hints._armed[armed] = now + 5
    assert rig.hints.maintenance_settled(rig.key, rig.home, now)
    assert not rig.hints.maintenance_settled(rig.key, rig.home, now + 5)
    rig.hints._armed.pop(armed)
    rig.hints._continuation_seen[rig.key] = (1, {}, None)
    assert not rig.hints.maintenance_settled(rig.key, rig.home, now)


@pytest.mark.parametrize("settled", (True, False))
def test_the_audit_recomputes_only_people_that_moved(tmp_path, monkeypatch, settled):
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    names = "quiet", "busy", "noted"
    owners = tmp_path / "owners"
    for name in names:
        (owners / "providers" / "feishu" / "users" / name).mkdir(parents=True)
    home = SimpleNamespace(owners_dir=owners, root=tmp_path)
    loop = loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=SimpleNamespace(home_paths=home, config=AgentConfig())))
    asked, due, history = [], [], []
    noted = OwnerIdentity.provider_user("feishu", "noted")
    loop._priority["feishu", "user", "noted"] = noted  # 有提示的人不靠抽查放过
    loop._wake_hints = SimpleNamespace(
        index=object(), _hint_failures=0, note_maintenance=lambda *args, **options: False,
        maintenance_settled=lambda key, folder, now: asked.append((key[2], folder.name)) or (settled and key[2] == "quiet"))
    monkeypatch.setattr(loops, "owner_maintenance_due", lambda folder, now: due.append(folder.name) or False)
    monkeypatch.setattr(loop, "_advance_scoped_scheduler_history", lambda identity, key: history.append(identity.owner_id))
    reports = []
    while not loop._discovery_seeded:
        loop._discover_maintenance_owners(100.0, reports, set(), float("inf"), 64)
    assert sorted(asked) == [("busy", "busy"), ("quiet", "quiet")]
    assert sorted(due) == (["busy", "noted"] if settled else sorted(names))
    assert sorted(history) == sorted(names) and [report.status for report in reports] == ["not_due"] * 3


def test_one_failing_quiet_person_does_not_stop_the_audit(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.owner_write_errors import BackgroundCommitRefused
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    home = SimpleNamespace(owners_dir=tmp_path / "owners", root=tmp_path)
    loop = loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=SimpleNamespace(home_paths=home, config=AgentConfig())))
    identity, reports, printed = OwnerIdentity.provider_user("feishu", "quiet"), [], []
    monkeypatch.setattr(loops, "_print_gateway_loop_error", lambda *args: printed.append(args[:2]))

    def fail(*_args):
        raise problem

    monkeypatch.setattr(loop, "_advance_scoped_scheduler_history", fail)
    problem = OSError("history cannot be read")
    loop._advance_settled_owner(identity, ("feishu", "user", "quiet"), reports)
    assert printed == [("gateway_owner_maintenance.owner", "feishu/user/quiet")] and len(reports) == 1
    problem = BackgroundCommitRefused("stopping")
    with pytest.raises(BackgroundCommitRefused):
        loop._advance_settled_owner(identity, ("feishu", "user", "quiet"), reports)


@RIG
def test_a_due_time_is_computed_with_one_look_into_the_database(rig, monkeypatch):
    rig.settle("soft")
    opened, real = [], sqlite3.connect

    def connect(database, *args, **options):
        opened.append(os.path.basename(str(database).split("?")[0]))
        return real(database, *args, **options)

    monkeypatch.setattr(sqlite3, "connect", connect)
    for ask in (lambda: owner_maintenance_due(rig.home), lambda: rig.hints.note_maintenance(rig.key, rig.home)):
        opened.clear()
        ask()
        assert opened.count("runtime.db") <= 1, opened


@pytest.fixture
def lists(rig, monkeypatch):
    """会话待办的列表：文件看起来都放了一会儿，只拨“看的时刻”。"""
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda ns: time.time_ns() + 5_000_000_000 - ns >= 2_000_000_000)
    tasks = rig.store.session_tasks
    _add(tasks, "first")
    return tasks


def _add(tasks, goal):
    tasks.create(SessionTaskDraft(sender_thread_id="sender", target_thread_id="reader", goal=goal))


def _refresh(tasks):
    return tasks.refresh_list_index(budget=RetentionScanBudget.default(None))


@RIG
def test_a_finished_list_is_not_opened_again_until_its_database_moves(rig, lists, monkeypatch):
    while _refresh(lists)["coverage"] != "complete":
        pass
    time.sleep(0.02)
    first = _refresh(lists)
    again, seen = _file_operations(monkeypatch, lambda: _refresh(lists))
    assert again == first and first["coverage"] == "complete"
    assert not (seen["connect"] or seen["open"])
    time.sleep(0.02)
    _add(lists, "second")
    moved = _refresh(lists)
    assert moved["coverage"] == "complete" and moved["publication_position"] == first["publication_position"] + 1


@RIG
def test_a_commit_by_somebody_else_is_seen_by_the_list(rig, lists):
    while _refresh(lists)["coverage"] != "complete":
        pass
    time.sleep(0.02)
    first = _refresh(lists)
    with sqlite3.connect(runtime_db_path(rig.home)) as other:
        other.execute("UPDATE conv_list_meta SET value='0' WHERE key='complete'")
    other.close()
    assert _refresh(lists)["coverage"] == "complete"
    with sqlite3.connect(runtime_db_path(rig.home)) as other:
        rows = other.execute("SELECT DISTINCT value FROM conv_list_meta WHERE key='complete' AND index_kind='sessiontasklist'").fetchall()
    other.close()
    assert rows == [("1",)], first
