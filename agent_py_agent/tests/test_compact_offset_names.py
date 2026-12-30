"""按目录项实际名称退役旧库，固定代次锁只做必要的两次取证。"""
from collections import Counter

from agent_py_agent.agent.conversation.hamt_reachability import _Directory
from agent_py_agent.tests.test_compact_lane_offsets import _ledger, _pass
from agent_py_agent.tests.test_compact_lane_offsets import owner as owner
from agent_py_agent.tests.test_fr_cp_j1_no_offset_db import _line, _row


def test_only_exact_names_can_be_removed(owner):
    for tid in ("upper", "thread", "side", "lock", "loose", "copy"):
        log, _ = _ledger(owner, tid)
    root = log.parent
    preserve = (
        ".upper.jsonl.OFFSETS.SQLITE3", ".THREAD.jsonl.offsets.sqlite3",
        ".side.jsonl.offsets.sqlite3-WAL", ".side.jsonl.offsets.sqlite3-SHM",
        ".lock.jsonl.offsets.sqlite3.GENERATION.LOCK", ".LOOSE.jsonl.offsets.sqlite3-wal",
        ".COPY.jsonl.offsets.sqlite3.damaged-" + "a" * 32,
    )
    for name in preserve:
        (root / name).write_bytes(b"keep")
    before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in root.iterdir()}
    (root / ".side.jsonl.offsets.sqlite3").touch()
    (root / ".lock.jsonl.offsets.sqlite3").touch()
    _pass(owner)
    after = {p.name: (p.stat().st_ino, p.read_bytes()) for p in root.iterdir()}
    assert before.items() <= after.items(), before.keys() - after.keys()
    assert ".side.jsonl.offsets.sqlite3" not in after


def test_generation_only_costs_two_stamps(owner, monkeypatch):
    directory = owner.owner_compact_dir / "conversations"
    directory.mkdir(parents=True)
    suffix = ".offsets.sqlite3.generation.lock"
    for n in range(10000):
        name = f"t{n}.jsonl"
        (directory / name).write_bytes(_line(dict(_row(1), thread_id=f"t{n}")))
        (directory / ("." + name + suffix)).touch(mode=0o600)
    counts = Counter()
    stamp = _Directory.stamp

    def count(opened, leaf):
        if leaf.endswith(suffix):
            counts[leaf] += 1
        return stamp(opened, leaf)

    monkeypatch.setattr(_Directory, "stamp", count)
    removed = _pass(owner)
    samples = [sum(counts[f".t{n}.jsonl{suffix}"] for n in range(size)) for size in (1000, 10000)]
    assert samples == [2000, 20000]
    assert removed == 10000 and all(path.suffix == ".jsonl" for path in directory.iterdir())
