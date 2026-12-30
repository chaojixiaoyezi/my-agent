"""真正的写者在清扫进程持锁时已打开旧锁，取锁后必须重新核对身份。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.common.json_io import append_private_jsonl_records, locked_json_path
from agent_py_agent.agent.conversation.compact_reachability import _journal_stamp, _purge_retired
from agent_py_agent.agent.conversation.hamt_reachability import _LaneWork
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store.retired_thread_journal import retired_thread_row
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
from agent_py_agent.tests.test_issues_w3_compact_reachability import aged, request_for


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
