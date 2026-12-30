"""真正的写者在清扫进程持锁时已打开旧锁，取锁后必须重新核对身份。"""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records, locked_json_path
from agent_py_agent.agent.conversation.compact_reachability import _journal_stamp, _purge_retired
from agent_py_agent.agent.conversation.hamt_reachability import _LaneWork
from agent_py_agent.agent.memory_store.retired_thread_journal import retired_thread_row
from agent_py_agent.tests.test_compact_lane_offsets import _ledger, _pass
from agent_py_agent.tests.test_compact_lane_offsets import owner as owner
from agent_py_agent.tests.test_fr_cp_j1_no_offset_db import _line, _row
from agent_py_agent.tests.test_issues_w3_compact_reachability import aged, request_for


def test_retired_trees_with_only_lock_anchors_do_not_open_ledger_locks(owner):
    root = owner.owner_compact_dir
    logs = root / "conversations"
    logs.mkdir(parents=True)
    rows, anchors = [], []
    for n in range(10000):
        tid = f"retired-{n}"
        anchor = root / "evidence" / tid / ".nodes.sqlite3.generation.lock"
        anchor.parent.mkdir(parents=True)
        anchor.touch(mode=0o600)
        anchors.append((anchor, anchor.stat().st_ino))
        rows.append(retired_thread_row(owner, thread_id=tid, conversation_root="conversations",
                                       action_id=tid, trash_container=f"trash/{tid}", retired_at=1.0))
    append_private_jsonl_records(owner.owner_data_dir / "retention/retired_threads.jsonl", rows)
    proof = _journal_stamp(owner)
    writes, samples = [], []
    request = request_for(owner, commit=lambda op: (writes.append(1), op())[1])
    # 直接计逐线程清理的调用，隔离台账前瞻的成本；每行及两个采样点都用同一份真实台账。
    for n, row in enumerate(rows, 1):
        assert _purge_retired(_LaneWork(request), root, row, proof)
        if n in (1000, 10000):
            samples.append((len(writes), len(list(logs.iterdir()))))
    assert samples == [(0, 0), (0, 0)]
    leaf = anchor.with_name("old.bin")
    leaf.write_bytes(b"retired")
    work = _LaneWork(request)
    while not _purge_retired(work, root, row, proof):
        assert work.exhausted()
        work = _LaneWork(request)
    assert writes and not leaf.exists() and not list(logs.iterdir())
    assert all(p.stat().st_ino == inode for p, inode in anchors)


_WRITER = """
import json, os, sys
from pathlib import Path
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.conversation import compact_checkpoint as cp
path, row = Path(sys.argv[1]), json.loads(sys.argv[2])
flock = json_io._flock_descriptor
opened = []
def pause(fd, *, blocking):
    opened.append(os.fstat(fd).st_ino)
    if len(opened) == 1:
        print(opened[0], flush=True)
        assert sys.stdin.readline()
    flock(fd, blocking=blocking)
json_io._flock_descriptor = pause
assert sys.stdin.readline()
with json_io.locked_json_path(path):
    print(opened[-1], flush=True)
    json_io.append_private_jsonl_records_unlocked(path, [row])
    cp._maintain_active_checkpoints(path.parent.parent, row["thread_id"], path)
"""


@pytest.mark.skipif(os.name != "posix", reason="验证已打开锁在脱链后的 flock 行为")
def test_waiter_reopens_after_cleanup(owner):
    log, _ = _ledger(owner)
    lock = Path(str(log) + ".lock")
    copy = owner.owner_compact_dir / "archive/fixture" / ("a" * 64 + ".checkpoint.json")
    copy.parent.mkdir(parents=True)
    copy.write_bytes(_line(_row(3)))
    aged(copy)
    before = set(log.parent.iterdir())
    with subprocess.Popen([sys.executable, "-c", _WRITER, str(log), json.dumps(_row(3))],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as writer:
        opened = []

        def commit(operation):
            result = operation()
            if not copy.exists() and not opened:
                writer.stdin.write("start\n")
                writer.stdin.flush()
                opened.append(int(writer.stdout.readline()))
                assert opened == [lock.stat().st_ino]
            return result

        assert _pass(owner, commit) == 1 and opened
        assert set(log.parent.iterdir()) == before
        with locked_json_path(log):
            current = lock.stat().st_ino
            assert current != opened[0]
        used, _ = writer.communicate("continue\n", timeout=20)
        assert writer.returncode == 0
        assert int(used) == current
    assert [json.loads(line) for line in log.read_bytes().splitlines()] == [_row(n) for n in (1, 2, 3)]
    assert json.loads(log.with_suffix(".meta.json").read_bytes())["latest_generation"] == 3


@pytest.mark.skipif(os.name != "posix", reason="用 SIGKILL 中断清理，下一片恢复")
@pytest.mark.parametrize("suffix", ["-wal", ""])
def test_killed_cleanup_does_not_block_the_writer(owner, suffix):
    log, _ = _ledger(owner)
    db = log.with_name("." + log.name + ".offsets.sqlite3")
    db.touch()
    wal = Path(str(db) + "-wal")
    wal.touch()
    child = """
import sys
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation import compact_reachability as reach
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
from agent_py_agent.tests.test_compact_lane_offsets import _pass
root, provider, kind, uid, cut = sys.argv[1:]
home = home_paths_with_owner(home_paths(root), resolve_owner_home(root, OwnerIdentity(provider, kind, uid)))
unlink = reach._unlink_offset
def interrupt(directory, name):
    unlink(directory, name)
    if name == cut:
        print("cut", flush=True)
        assert sys.stdin.readline()
reach._unlink_offset = interrupt
_pass(home)
"""
    args = [sys.executable, "-c", child, str(owner.root), owner.owner_provider,
            owner.owner_kind, owner.owner_home_dir.name, db.name + suffix]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as cleaner:
        assert cleaner.stdout.readline().strip() == "cut"
        assert not db.exists() and wal.exists() == (suffix == "")
        with pytest.raises(BlockingIOError), locked_json_path(log, blocking=False):
            pytest.fail("清理中不允许另一进程同时写入")
        cleaner.kill()
        assert cleaner.wait(timeout=30) == -signal.SIGKILL
    with locked_json_path(log, blocking=False), log.open("ab") as out:
        out.write(_line(_row(3)))
    _pass(owner)
    assert not list(log.parent.glob("*.offsets.sqlite3*"))
    assert log.read_bytes() == b"".join(_line(_row(n)) for n in (1, 2, 3))
