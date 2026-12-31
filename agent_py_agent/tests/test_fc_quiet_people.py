"""没动过的人：维护抽查凭期限依据的几个文件放过他，会话列表的维护凭库文件的时间放过他，都不打开他的库；一有改动就照旧。"""
from __future__ import annotations

import builtins
import io
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import settled_files
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.owner_wake_discovery import _SETTLED_RECHECK_SECONDS
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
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


def _maintained(rig, monkeypatch, rest=3600):
    """算过一次期限，而且还没到。"""
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda _changed: True)
    rig.hints.note_maintenance(rig.key, rig.home)
    rig.hints._armed[rig.key, "maintenance"] = time.time() + rig.shift + rest


def _grown(rig):
    with open(rig.home / "quota.json", "a", encoding="utf-8") as stream:
        stream.write(" ")


def _policy(rig):
    (rig.home / "retention.json").write_text("{}", encoding="utf-8")


def _state(rig):
    (rig.home / "data").mkdir(exist_ok=True)
    (rig.home / "data" / "maintenance.json").write_text('{"maintenance_epoch": 3}', encoding="utf-8")


def _rows(rig):
    with sqlite3.connect(rig.home / "owner_state.sqlite3") as connection:
        connection.execute("CREATE TABLE core_maintenance_rows(key TEXT)")


def _ledger(rig):
    (rig.home / ".owner-quota-ledger.json").write_text("{}", encoding="utf-8")


CHANGES = {"new-file": _policy, "changed-in-place": _grown, "state": _state, "state-rows": _rows, "ledger": _ledger}
TALK = {"commit": _runtime_wake, "commit-in-the-log": _logged_runtime_wake, "question": lambda rig: rig.say("one more question")}


@RIG
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_maintenance_of_a_person_is_settled_until_a_source_of_its_deadline_moves(rig, change, monkeypatch):
    (rig.home / "quota.json").write_text("{}", encoding="utf-8")
    assert not _settled(rig)  # 从没维护过，早就到期
    _maintained(rig, monkeypatch)
    answer, seen = _file_operations(monkeypatch, lambda: _settled(rig))
    assert answer and not (seen["connect"] or seen["open"] or seen["scandir"])
    change(rig)
    assert not _settled(rig)


@RIG
@pytest.mark.parametrize("talk", TALK.values(), ids=TALK)
def test_a_person_who_talks_costs_maintenance_a_glance(rig, talk, monkeypatch):
    _maintained(rig, monkeypatch)
    armed = dict(rig.hints._armed)
    talk(rig)
    due, seen = _file_operations(monkeypatch, lambda: rig.hints.note_maintenance(rig.key, rig.home))
    assert due is False and rig.hints._armed == armed
    assert not (seen["connect"] or seen["open"] or seen["scandir"]) and sum(seen.values()) <= 9


@RIG
def test_the_deadline_reads_nothing_beside_its_listed_sources(rig, monkeypatch):
    from agent_py_agent.agent.common import settled_files as files
    from agent_py_agent.agent.user_space import owner_maintenance

    for name in ("retention.json", "quota.json", ".owner-quota-ledger.json"):
        (rig.home / name).write_text("{}", encoding="utf-8")
    listed, read = [], set()
    monkeypatch.setattr(files, "settled_generation", lambda _question, paths: listed.extend(map(os.fspath, paths)))
    owner_maintenance.maintenance_deadline_generation(rig.home)
    with monkeypatch.context() as patch:
        for module, name in ((os, "open"), (builtins, "open"), (io, "open"), (sqlite3, "connect")):
            real = getattr(module, name)
            patch.setattr(module, name, lambda path, *args, _real=real, **options: (
                read.add(str(path).removeprefix("file:").split("?")[0]), _real(path, *args, **options))[1])
        rig.hints._maintenance_deadline(rig.key, rig.home, time.time(), None)
    inside = {path for path in read if path.startswith(f"{rig.home}{os.sep}") and os.path.isfile(path)}
    route = {str(rig.home / "runtime.db"), str(rig.home / "runtime.db.generation.lock")}  # 只问状态在旧文件还是在库里
    assert inside and inside - route <= set(listed)


@RIG
def test_the_deadline_is_computed_again_after_the_recheck_interval(rig, monkeypatch):
    _maintained(rig, monkeypatch)
    assert _settled(rig)
    generation, until = rig.hints._deadline_proofs[rig.key]
    assert until - time.monotonic() <= _SETTLED_RECHECK_SECONDS
    rig.hints._deadline_proofs[rig.key] = generation, time.monotonic()
    assert not _settled(rig)


@RIG
def test_a_deadline_or_an_unfinished_round_is_never_settled(rig, monkeypatch):
    _maintained(rig, monkeypatch)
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
    home = ensure_my_agent_home(tmp_path)
    loop = loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=SimpleNamespace(home_paths=home, config=AgentConfig())))
    asked, due, history = [], [], []
    noted = OwnerIdentity.provider_user("feishu", "noted")
    loop._priority["feishu", "user", "noted"] = noted  # 有提示的人不靠抽查放过
    loop._wake_hints = SimpleNamespace(
        index=object(), _hint_failures=0, note_maintenance=lambda *args, **options: False,
        maintenance_settled=lambda key, folder, now: asked.append((key[2], folder.name)) or (settled and key[2] == "quiet"))
    monkeypatch.setattr(loops, "owner_maintenance_due", lambda folder, now: due.append(folder.name) or False)
    entered = []
    monkeypatch.setattr(loops, "run_owner_retention_if_due", lambda home, **options: entered.append(
        home.owner_home_dir.name) or loops.OwnerMaintenanceResult(False, "not_due"))
    monkeypatch.setattr(loop, "_advance_scoped_scheduler_history", lambda identity, key: history.append(identity.owner_id))
    reports = []
    while not loop._discovery_seeded:
        loop._discover_maintenance_owners(100.0, reports, set(), float("inf"), 64)
    assert sorted(asked) == [("busy", "busy"), ("quiet", "quiet")]
    assert sorted(due) == (["busy"] if settled else ["busy", "quiet"])
    assert entered == ["noted"]  # 有提示的人不先问一遍，直接进正式入口，到没到期由入口自己判断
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
