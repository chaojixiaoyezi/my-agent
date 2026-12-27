"""引用构建期间的真实通道、策略和日轮次。"""
import hashlib
import io
import json
import os
import sys
import time
from collections import Counter

import pytest

from agent_py_agent.agent.conversation.immutable_node_store import ImmutableNodeStore
from agent_py_agent.agent.conversation.store_claims import BackgroundClaimPayload, _new_claim
from agent_py_agent.agent.user_space import storage_lanes as lanes
from agent_py_agent.tests.test_fr_compact_legacy_pointers import _owner

_DAY = 86400


@pytest.mark.parametrize("kind", ["conversation_messages", "conversation_ledgers"])
@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("n", [200, 2000])
def test_backlog(tmp_path, kind, channel, n):
    home = _owner(tmp_path / "home", channel, new=True)
    now = time.time() + 31 * _DAY
    conv = home.owner_home_dir / "conversations"
    if kind == "conversation_messages":
        root = conv / "messages"
        root.mkdir(parents=True, exist_ok=True)
        nodes = ImmutableNodeStore(root, ("archive", "history", "index"))
        (root / "history.manifest.json").write_text(json.dumps(dict(schema="conversation_transcript_segments.v1",
            thread_id="history", hot_base=0, segment_count=0, cold_message_count=0, index=None)))
        with nodes.connection(write=True) as db:
            for i in range(n + 1):
                data = json.dumps({"entries": {str(i): i}}).encode()
                name = hashlib.sha256(data).hexdigest() + ".json"
                nodes._insert(db, name, data, (), now - 10 * _DAY if i < n else now)
    else:
        folder = conv / ".ledger_archive/claims"
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(n + 1):
            record = _new_claim(BackgroundClaimPayload(f"history-{i}", "agent_event", now - 40 * _DAY, 60))
            record.update(status="done", finished_at=now - 40 * _DAY + 100)
            keep = folder / f"history-{i}.json"
            keep.write_text(json.dumps(record))
        os.utime(keep, (now, now))

    lane = lanes.resolve_storage_lane(kind)
    calls, cursor = Counter(), {}
    ignored = {"fspath", "_path_splitroot_ex", "_path_normpath", "getpid", "geteuid", "__enter__", "fileno"}

    def count(frame, event, op):
        if event == "c_call" and op.__name__ not in ignored and (op.__module__ in {"posix", "nt", "_io", "_sqlite3"}
                                  or isinstance(op.__self__, io.IOBase)):
            calls[op.__name__] += 1

    start, pages, previous = time.monotonic(), 0, sys.getprofile()
    sys.setprofile(count)
    try:
        for moment in ([now, now + 7 * _DAY] if kind == "conversation_messages" else [now]):
            for _ in range(n):
                pages += 1
                budget = lanes.StorageLaneBudget(lanes.STORAGE_LANE_SLICE_ENTRIES, lanes.STORAGE_LANE_SLICE_BYTES,
                                                 time.monotonic() + lanes.STORAGE_LANE_SLICE_MS / 1000)
                result = lane(lanes.StorageLaneRequest(kind, home, moment, cursor, budget, False, False, None, None))
                assert result["items"] <= budget.max_items and not result.get("errors"), str(result)[:500]
                cursor = json.loads(json.dumps(result["cursor"]))
                if result["complete"]:
                    break
            assert result["complete"], str(result)[:500]
    finally:
        sys.setprofile(previous)
    print(channel, kind, n, pages, round(time.monotonic() - start, 4), calls.total(), calls.total() / n, calls)
    if kind == "conversation_messages":
        with nodes.connection() as db:
            assert db.execute("SELECT name FROM nodes").fetchall() == [(name,)]
    else:
        assert list(folder.iterdir()) == [keep]
    assert calls.total() <= 40 * n
