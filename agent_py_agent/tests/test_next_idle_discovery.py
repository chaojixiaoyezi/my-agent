"""发现器安静时逐户计费，外部写回仍由原判据发现。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.tests.test_hist_people import _history, _measure
from agent_py_agent.tests.test_quiet_owner_probe import _Rig

KEPT_VIEW = False


@pytest.mark.parametrize("kind", ("main", "user"))
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_quiet_sources_and_independent_writers(tmp_path, monkeypatch, kind, history, capsys):
    rig = _Rig(tmp_path, kind, monkeypatch)
    try:
        _history(rig.home, history)
        rig.curated()
        schedule = rig.home / "data/scheduler/store.json"
        schedule.parent.mkdir(parents=True, exist_ok=True)
        schedule.write_text('{"jobs":{},"runs":{}}')
        rig.settle("none")
        result, paths, calls = _measure(monkeypatch, rig.home, rig.look)
        assert result == ("none", True)
        inspected = []
        for name in ("_owner_has_hard_facts", "_owner_has_soft_facts", "_has_due_scheduler_fact"):
            original = getattr(discovery, name)

            def record(*args, _fn=original, **kwargs):
                inspected.append(_fn.__name__)
                return _fn(*args, **kwargs)

            monkeypatch.setattr(discovery, name, record)
        raw, reads = type(schedule).read_text, []

        def observe(path, *args, **kwargs):
            if path == rig.home / "memory/curator/state.json":
                reads.append(path)
            return raw(path, *args, **kwargs)

        monkeypatch.setattr(type(schedule), "read_text", observe)
        # 另一个进程在原文件就地写入。不能只看上级目录或本进程序号。
        subprocess.run([sys.executable, "-I", "-c", """
import sys
from pathlib import Path
Path(sys.argv[1]).write_text('{"runs":{"new":{"status":"queued"}},"jobs":{}}')
""", str(schedule)], check=True)
        assert rig.look() == ("hard", False)
        with capsys.disabled():
            print("quiet", kind, history, "owner", len(paths), "all", dict(calls), "changed", inspected, "curator", len(reads), flush=True)
        if sys.platform == "darwin":
            assert len(paths) <= 5
        assert inspected == ["_has_due_scheduler_fact"]
        assert not reads
        schedule.write_text('{"jobs":{},"runs":{}}')
        rig.settle("none")
        db = rig.home / "runtime.db"
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("BEGIN")
            connection.execute("SELECT 1 FROM wake_queue LIMIT 1").fetchone()
            before = db.stat().st_mtime_ns
            subprocess.run([sys.executable, "-I", "-c", """
import sqlite3,sys
db=sqlite3.connect(sys.argv[1])
with db:
    db.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at) VALUES('new','new',1,1,1)")
db.close()
""", str(db)], check=True)
            assert db.stat().st_mtime_ns == before
            assert rig.look() == ("hard", False)
    finally:
        rig.hints.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="本机目录通知")
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_subscribed_ancestor_change_and_descriptor_return(tmp_path, monkeypatch, history):
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        _history(rig.home, history)
        rig.curated()
        folder = rig.home / "agents/old"
        folder.mkdir(parents=True)
        state = folder / "state.json"
        state.write_text('{"run_id":"old","status":"DONE"}')
        rig.settle("none")
        feed = rig.hints.discovery._settled[rig.key].watched.subscription.feed
        assert 0 < len(feed.handles) <= feed.capacity
        stamp = time.time() - 60
        folder.rename(rig.home / "previous")
        folder.mkdir()
        state.write_text('{"run_id":"old","status":"DONE","runtime_closeout_pending":true}')
        os.utime(folder, (stamp, stamp))
        assert rig.look() == ("hard", False)
        assert not feed.handles
    finally:
        rig.hints.close()
    assert feed.queue.closed
