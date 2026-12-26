"""按生产节拍推进十分钟。所有人经过原分页器，普通主用户仍单独核对。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import cache_freshness, settled_files, step_looks
from agent_py_agent.agent.io.sqlite_scope import sqlite_request_scope
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_directory_index
from agent_py_agent.agent.user_space.owner_quota import LocalUserQuotaLimits
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_hist_people import _gateway
from agent_py_agent.tests.test_hist_quiet import _history
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False


def _prepare(root, owners, count):
    users = root / "owners/providers/feishu/users"
    base = root / "owners/local/main"
    # 多个进程共享的账本根会让简单布局的全目录订阅失去覆盖，仍走原始整轮间隔。
    (base.parent / ".my-agent-runtime/process_sessions").mkdir(parents=True)
    history = "".join('{"run_id":"r%d","job_id":"closed","status":"succeeded","finished_at":2}\n' % i
                      for i in range(1000))
    now = time.time()
    marker = json.dumps(dict(last_attempt_at=now, last_daily_cleanup_at=now, last_success_at=now,
                             maintenance_epoch=1, maintenance_partial=False, status="success"))
    policy = json.dumps(MemoryRetentionPolicy().to_dict())
    quota = json.dumps(LocalUserQuotaLimits().to_dict())
    homes = [base, *(users / name for _, _, name in owners)]
    for home in homes:
        folder = home / "data/scheduler"
        folder.mkdir(parents=True)
        (folder / "history.jsonl").write_text(history)
        (folder / "store.json").write_text('{"jobs":{},"runs":{}}')
        (home / "data/maintenance.json").write_text(marker)
        (home / "retention.json").write_text(policy)
        (home / "quota.json").write_text(quota)
    for home in homes[:2]:
        _history(home, count)
    return users, base


def _ten_minutes(root, population, monkeypatch, capsys):
    count = 450 * population
    with _gateway(root, count, population) as (hints, owners, _), monkeypatch.context() as patch:
        users, base = _prepare(root, owners, count)
        clock = SimpleNamespace(now=time.time() + 120, tick=time.monotonic() + 120, perf_counter=time.perf_counter)
        clock.time = lambda: clock.now
        clock.time_ns = lambda: int(clock.now * 1e9)
        clock.monotonic = lambda: clock.tick
        for module in (discovery, activity, cache_freshness, settled_files, owner_directory_index):
            patch.setattr(module, "time", clock)
        probe = hints.discovery
        probe.activate_revisions(hints._source_current)
        identity = OwnerIdentity.local_main()
        key = activity.owner_key(identity)
        target = discovery.OwnerHomeDiscoveryTarget(identity, base)

        def visit_base():
            proven = [key] if probe._proven(key) else []
            looks = discovery._QuietLooks(proven, key, activity.next_hint_revision())
            with step_looks.one_step(), sqlite_request_scope():
                assert probe._look(key, target, looks) == "none"
                probe._note_quiet_facts(looks)

        def advance(when):
            clock.now += when - clock.tick
            clock.tick = when

        def scan(when):
            advance(when)
            cursor, visited, hard = None, 0, []
            for number in range(1, 512):
                page = probe.page(hints.home.owners_dir, limit=16, after_cursor=cursor)
                hard.extend(owner.owner_id for owner in page.hard_owners)
                visited += page.scanned
                cursor = page.next_cursor
                if cursor is None:
                    assert not probe._sweep_failed
                    return visited, number, hard
            raise AssertionError("整轮未在分页预算内结束")

        for _ in range(4):
            visit_base()
            assert scan(clock.tick)[0] == population, set(probe._settled) - set(owners) - {key}
            advance(probe.next_sweep_at)
        assert len(probe._settled) == population + 1
        charges, raw = Counter(), os.lstat
        prefix, main = str(users) + os.sep, str(base)

        def stat(path, *, dir_fd=None):
            name = os.fspath(path)
            if isinstance(name, str):
                if name.startswith(prefix):
                    charges[name[len(prefix):].split(os.sep)[0]] += 1
                elif name == main or name.startswith(main + os.sep):
                    charges["main"] += 1
            return raw(path, dir_fd=dir_fd)

        start = at = clock.tick
        polls = 0
        poll = discovery.QuietOwnerRevisions.poll

        def count_poll(feed):
            nonlocal polls
            polls += 1
            return poll(feed)

        def idle_until(end):
            nonlocal at
            pages = visits = laps = 0
            while at < end:
                advance(at)
                visit_base()
                seen, n, hard = scan(at)
                assert not hard
                visits += seen
                pages += n
                laps += int(seen != 0)
                at = min(probe.next_sweep_at, probe.next_review_at)
                assert at > clock.tick
            return visits, pages, laps

        patch.setattr(os, "lstat", stat)
        patch.setattr(discovery.QuietOwnerRevisions, "poll", count_poll)
        # 从应当扫盘的一刻起算首分钟，整轮的开销和两次扫盘之间的复查分别可见。
        first, calls = _file_operations(patch, lambda: idle_until(start + 60))
        with capsys.disabled():
            print("idle-60s", population, "visits", first[0], "pages", first[1], "calls", sum(calls.values()),
                  "polls", polls, "main", charges["main"], "peak", max(charges[k[-1]] for k in owners), flush=True)
        assert first[0] == population and first[2] == 1
        # 每户至多一次通知读取，另计每页首尾和单独核实的主用户。
        assert polls <= population + 2 * first[1] + 2
        rest, later = _file_operations(patch, lambda: idle_until(start + 600))
        visits, pages, laps = (a + b for a, b in zip(first, rest, strict=True))
        calls += later
        maximum = max(charges[owner[-1]] for owner in owners)
        total = sum(calls.values())
        with capsys.disabled():
            print("minutes", population, count, "visits", visits, "pages", pages, "laps", laps,
                  "owner-max", maximum / laps, "main", charges["main"], "total", total, "rate", total / 600,
                  "polls", polls, "per-owner", dict(Counter(charges[item[-1]] for item in owners)),
                  dict(calls), flush=True)
        assert visits == population * laps
        # 上一版的进程没有发送变更提示。下一次原定扫盘必须发现最后一户新写的调度。
        path = users / owners[-1][-1] / "data/scheduler/store.json"
        subprocess.run([sys.executable, "-I", "-c", """
import sys
from pathlib import Path
Path(sys.argv[1]).write_text('{"jobs":{},"runs":{"new":{"status":"queued"}}}')
""", str(path)], check=True)
        assert owners[-1][-1] in scan(probe.next_sweep_at)[2]
        # 新一页必须重新查上级。末级目录未变，但上级改成指向其他位置的链接。
        previous = root.with_name(root.name + "-previous")
        root.rename(previous)
        root.symlink_to(previous, target_is_directory=True)
        try:
            with pytest.raises(ValueError, match="发现目录已换址"):
                scan(probe.next_sweep_at)
        finally:
            root.unlink()
            previous.rename(root)
        return visits, total, maximum / laps, charges["main"]


def test_ten_minutes_same_idle_work(tmp_path, monkeypatch, capsys):
    small, large = [_ten_minutes(tmp_path / str(n), n, monkeypatch, capsys) for n in (100, 1000)]
    for _, total, maximum, main in (small, large):
        assert total < 50 * 600
        if sys.platform == "darwin":
            assert maximum <= 5 and main <= 50
    if sys.platform == "darwin":
        assert abs(large[1] - small[1]) <= 5 * abs(large[0] - small[0])
