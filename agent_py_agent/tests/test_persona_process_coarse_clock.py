"""私有的默认账号，只观察真实来源读取如何跨过同刻度预热。"""
import json
import os
from collections import Counter
from contextlib import ExitStack
from functools import wraps
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.capability.agents_source_processes import process_source_configurations


def _ordinary_layout(root, count):
    main = root / "owners/local/main"
    platform = root / "owners/providers/feishu"
    for directory in (main.parent / "users", platform / "users", platform / "groups"):
        directory.mkdir(parents=True)
    for home in (main, *(platform / "users" / f"sample{i:05}" for i in range(count - 1))):
        (home / "persona").mkdir(parents=True)
        for name in ("SOUL.md", "USER.md", "AGENTS.md"):
            (home / name).write_text("普通合成默认资料\n")
    containers = (root / "owners", main.parent, main.parent / "users", platform.parent,
                  platform / "users", platform / "groups")
    return main, max(max(info.st_mtime_ns, info.st_ctime_ns) for info in map(os.stat, containers))


def _measure(call):
    names = ("lstat", "stat", "open", "scandir", "listdir")
    counts = Counter()

    def recorder(name):
        original = getattr(os, name)

        @wraps(original)
        def count(*args, **kwargs):
            counts[name] += 1
            return original(*args, **kwargs)

        return count

    with ExitStack() as stack:
        for name in names:
            stack.enter_context(patch.object(os, name, recorder(name)))
        result = call()
    return result, tuple(counts[name] for name in names)


def test_really_hot_source_configuration_is_owner_count_independent(tmp_path, monkeypatch):
    # 模拟粗粒度文件系统的比较窗口，文件、目录项及所有 I/O 均走真实实现。
    tick = 4_000_000
    clock = SimpleNamespace(now=0, time_ns=lambda: clock.now)
    monkeypatch.setattr(policy, "_PERSONA_TICK_NS", tick)
    monkeypatch.setattr(policy, "time", clock)
    stable_counts = {}
    for size in (1, 100, 2000):
        main, newest = _ordinary_layout(tmp_path.resolve() / f"size{size}", size)

        def configurations():
            return process_source_configurations(main, full_access=True)

        clock.now = newest + 1
        first = configurations()
        recent_before_read = bool(policy._persona_owner_memos[main.parents[2]].recent_directories())
        clock.now = newest + tick + 1
        assert recent_before_read and configurations() == first
        assert policy._persona_owner_memos[main.parents[2]].recent_directories() == frozenset()
        observed, stable_counts[size] = _measure(configurations)
        print("734 PERSONA " + json.dumps({"size": size, "guarded": recent_before_read,
                                           "config": stable_counts[size]}, sort_keys=True))
        assert first == observed and len(observed) == 1
    assert stable_counts[1] == stable_counts[100] == stable_counts[2000], stable_counts
