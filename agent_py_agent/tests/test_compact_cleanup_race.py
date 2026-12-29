"""前一位清理者刚摘锁，下一位只收回自己实际建出的空锁。"""
import os
import subprocess
import sys

import pytest

from agent_py_agent.tests.test_compact_lane_offsets import _ledger, _pass
from agent_py_agent.tests.test_compact_lane_offsets import owner as owner
from agent_py_agent.tests.test_fr_cp_j1_no_offset_db import _line, _row
from agent_py_agent.tests.test_issues_w3_compact_reachability import aged


_CLEANER = """
import sys
from pathlib import Path
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.tests.test_compact_lane_offsets import _pass
root, provider, kind, uid, lock, copy = sys.argv[1:]
home = home_paths_with_owner(home_paths(root), resolve_owner_home(root, OwnerIdentity(provider, kind, uid)))
def commit(operation):
    if Path(lock).exists() and Path(copy).exists():
        print('held', flush=True)
        assert sys.stdin.readline()
    return operation()
assert _pass(home, commit) == 1
"""


@pytest.mark.skipif(os.name != "posix", reason="验证持锁摘除和另一进程排他新建的交错")
def test_other_cleaner_finishes_just_before_open(owner, monkeypatch):
    log, _ = _ledger(owner)
    before = log.stat().st_ino, log.read_bytes()
    lock = log.with_suffix(".jsonl.lock")
    copy = owner.owner_compact_dir / "archive/fixture" / ("a" * 64 + ".checkpoint.json")
    copy.parent.mkdir(parents=True)
    copy.write_bytes(_line(_row(3)))
    aged(copy)
    args = [sys.executable, "-c", _CLEANER, str(owner.root), owner.owner_provider, owner.owner_kind,
            owner.owner_home_dir.name, str(lock), str(copy)]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as first:
        assert first.stdout.readline().strip() == "held"
        original = os.open

        def interleave(name, *args, **kwargs):
            if first.returncode is None and os.path.basename(name) == lock.name:
                assert lock.exists() and copy.exists()
                first.communicate("go\n", timeout=30)
                assert first.returncode == 0 and not copy.exists()
            return original(name, *args, **kwargs)

        monkeypatch.setattr(os, "open", interleave)
        assert _pass(owner) == 0 and first.returncode == 0
    assert (log.stat().st_ino, log.read_bytes()) == before
    assert list(log.parent.iterdir()) == [log]
