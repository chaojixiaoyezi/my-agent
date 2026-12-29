"""普通和飞书账户的清扫共用原通道、账本和写门。"""
import json
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation.compact_checkpoint import committed_compact_checkpoint_chain
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.runtime_db.recovery_guard import runtime_db_generation_guard
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    resolve_storage_lane,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_fr_cp_j1_no_offset_db import _line, _row
from agent_py_agent.tests.test_issues_w3_compact_reachability import request_for


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_fixture")])
def owner(tmp_path, request):
    return home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, request.param))


def _ledger(owner, tid="fixture"):
    log = owner.owner_compact_dir / "conversations" / f"{tid}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    thread = ConversationThread(tid, "fixture", compact_checkpoint_id="legacy-2", compact_generation=2)
    header = owner.owner_home_dir / "conversations/threads" / f"{tid}.json"
    header.parent.mkdir(parents=True, exist_ok=True)
    header.write_text(json.dumps(thread.to_dict()))
    log.write_bytes(b"".join(_line(dict(_row(n), thread_id=tid)) for n in (1, 2)))
    return log, thread


def _pass(owner, commit=None):
    cursor, deleted = {}, 0
    while True:
        req = request_for(owner, cursor=cursor, commit=commit)
        result = validate_lane_receipt(resolve_storage_lane(req.kind)(req))
        assert not result["errors"], result
        deleted += result["deleted_items"]
        if result["complete"]:
            return deleted
        assert result["deferred_reason"] == "budget_exhausted"
        cursor = result["cursor"]


def test_old_files_and_busy_reader(owner):
    log, thread = _ledger(owner)
    agent = SimpleNamespace(home_paths=owner)
    rows = committed_compact_checkpoint_chain(agent, thread)
    assert [row["generation"] for row in rows] == [1, 2]
    db = log.with_name("." + log.name + ".offsets.sqlite3")
    lock = log.with_suffix(".jsonl.lock")
    lock.touch(mode=0o600)
    log.with_suffix(".meta.json").write_bytes(b"{}")
    kept = {p: (p.stat().st_ino, p.read_bytes()) for p in log.parent.iterdir()}
    with runtime_db_generation_guard(db), closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE offsets (offset INTEGER PRIMARY KEY)")
        before = set(log.parent.iterdir())
        assert _pass(owner) == 0 and set(log.parent.iterdir()) == before
        assert conn.execute("SELECT count(*) FROM offsets").fetchone() == (0,)
    with closing(sqlite3.connect(db)) as conn:
        assert _pass(owner) == 0 and set(log.parent.iterdir()) == before
        assert conn.execute("SELECT count(*) FROM offsets").fetchone() == (0,)
    # SQLite 自己提交时会删除 -journal，关库后再布置同名前缀的保留样本。
    for suffix in (".bak", "-journal", ".damaged-" + "a" * 31, "-wal.damaged-" + "z" * 32, ".lock"):
        other = db.with_name(db.name + suffix)
        other.write_bytes(b"preserve")
        kept[other] = (other.stat().st_ino, other.read_bytes())
    for part in ("", "-wal", "-shm"):
        for damage in ("", ".damaged-" + "aB13" * 8):
            db.with_name(db.name + part + damage).touch()
    assert _pass(owner) == 7
    assert {p: (p.stat().st_ino, p.read_bytes()) for p in log.parent.iterdir()} == kept
    assert committed_compact_checkpoint_chain(agent, thread) == rows


@pytest.mark.parametrize("count", [1000, 10000])
def test_missing_costs_one_look_no_writes(owner, count, monkeypatch):
    for n in range(count):
        log, _ = _ledger(owner, f"t{n}")
    probes = []

    def instrument(stat):
        def counted(name, *args, **kwargs):
            if ".offsets.sqlite3" in str(name):
                probes.append(name)
            return stat(name, *args, **kwargs)
        return counted

    monkeypatch.setattr(os, "lstat", instrument(os.lstat))
    monkeypatch.setattr(os, "stat", instrument(os.stat))
    assert _pass(owner, lambda op: pytest.fail("查看账本不应请求写入")) == 0
    assert len(list(log.parent.iterdir())) == count
    assert len(probes) == len(set(probes)) == count
