"""K0b：只比较合成 owner 的文件实物数，不把它当作迁移或性能验收。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.bench.storage_file_actions import STEPS, measure
from scripts.bench.storage_file_census import SEALED, aggregate, census, fresh_sample, write_result
from scripts.bench.storage_file_classes import GATEWAY, GROUP, LOCAL, USER, classify

BASELINE = Path(__file__).resolve().parents[2] / "scripts/bench/storage_file_count_baseline.json"


def _ratchet(actual, baseline):
    assert actual["steps"] == baseline["steps"] == list(STEPS)
    assert set(actual["counts"]) == set(baseline["counts"]) == {LOCAL, USER, GATEWAY}
    failures = []
    for kind, rows in actual["counts"].items():
        expected = baseline["counts"][kind]
        for label, counts in rows.items():
            limits = expected.get(label, [0] * len(STEPS))
            assert len(counts) == len(limits) == len(STEPS)
            previous = allowed = 0
            for step, count, limit in zip(STEPS, counts, limits, strict=True):
                assert type(count) is int and type(limit) is int and min(count, limit) >= 0
                if count > limit:
                    failures.append(f"{kind} {step} {label}: {count} > {limit}")
                elif count - previous > max(0, limit - allowed):
                    failures.append(f"{kind} {step} {label}: +{count - previous} > +{max(0, limit - allowed)}")
                previous, allowed = count, limit
    if failures:
        raise AssertionError("实物或单步增长超过基线：\n" + "\n".join(failures))


def test_two_owner_storage_after_each_action():
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    _ratchet(measure(), baseline)


def test_one_file_over_budget_fails_and_removal_restores():
    with fresh_sample() as (root, snapshot):
        records = root / "owners/local/main/workspace/runtime/workspaces/seed/local_store/files"
        records.mkdir(parents=True)
        (records / "first.txt").write_bytes(b"one")
        label = "history:X11.local_store_files"

        def sample():
            count = snapshot()["classes"][LOCAL][label]["files"]
            return {"steps": list(STEPS), "counts": {
                LOCAL: {label: [1] * (len(STEPS) - 1) + [count]}, USER: {}, GATEWAY: {}}}

        baseline = sample()
        added = records / "second.txt"
        added.write_bytes(b"two")
        with pytest.raises(AssertionError, match=r"idle_600s history:X11.*2 > 1"):
            _ratchet(sample(), baseline)
        added.unlink()
        _ratchet(sample(), baseline)


def test_new_class_and_single_step_growth_cannot_hide_behind_lower_start():
    baseline = {"steps": list(STEPS), "counts": {LOCAL: {}, USER: {}, GATEWAY: {"a": [2] * 6}}}
    for rows, expected in (({"b": [1] * 6}, "1 > 0"), ({"a": [1, 2, 2, 2, 2, 2]}, r"\+1 > \+0")):
        actual = {"steps": list(STEPS), "counts": {LOCAL: {}, USER: {}, GATEWAY: rows}}
        with pytest.raises(AssertionError, match=expected):
            _ratchet(actual, baseline)


def test_identifiers_are_folded_and_gateway_counted_only_once():
    owners = "owners/providers/feishu/"
    workspace = "workspace/runtime/workspaces/"
    rows = [
        (owners + "users/private-a/" + workspace + "ws-a/conversations/messages/thread-a.jsonl", 5),
        (owners + "users/private-b/" + workspace + "ws-b/conversations/messages/thread-b.jsonl", 7),
        (owners + "groups/private-c/audit/2031-01-01.jsonl.lock", 0),
        ("owners/local/main/workspace/runtime/services/gateway/requests/done/private-d.json", 9),
        ("owners/local/main/workspace/private-e.txt", 12),
        ("owners/local/main/memory_archive/snapshots/context_bundles/2031-01-01/private-f.json", 4),
        ("owners/local/main/unknown/private-g.bin", 5),
    ]
    result = aggregate(rows)
    assert result["files"] == 7 and result["bytes"] == 42
    assert result["out"] == 1 and result["platform"] == 6
    assert result["classes"][USER] == {"history:X7.messages": {"files": 2, "bytes": 12}}
    assert result["classes"][GROUP] == {"lock:H0.audit": {"files": 1, "bytes": 0}}
    assert result["classes"][GATEWAY] == {"json:G.done": {"files": 1, "bytes": 9}}
    assert aggregate(rows, USER)["files"] == 2
    assert all(part not in json.dumps(result) for part in ("private-", "thread-", "ws-", "2031-"))
    for malformed in ("", "/etc", "foo/../a", "foo//a", "./a"):
        with pytest.raises(ValueError):
            classify(malformed)


@pytest.mark.parametrize(("path", "label"), [
    ("runtime.db", "sqlite:01.runtime"),
    ("runtime.db-shm", "sqlite:01.runtime"),
    ("runtime.db-wal", "sqlite:01.runtime"),
    ("runtime.db.generation.lock", "lock:01.runtime"),
    ("memory/long_term/memory.jsonl", "OUT.memory"),
    ("memory/curator/state.json", "json:M10.curator"),
    ("persona/thread_prefix/seed.json", "json:M8.thread_prefix"),
    ("USER.md", "OUT.persona"),
    ("permissions.json", "OUT.config"),
    ("permissions.json.lock", "lock:config"),
    ("data/plugins/environments/seed/db.sqlite3", "OUT.plugin_env"),
    ("workspace/runtime/workspaces/seed/conversations/messages/.key.jsonl.dedupe.sqlite3",
     "sqlite:14.message_dedupe"),
    ("workspace/runtime/workspaces/seed/subagents/.creation-roots/bucket/key.lock",
     "lock:X13.creation_roots"),
    ("workspace/runtime/workspaces/seed/subagents/tasks/task/work/agents/run/summary.md",
     "OUT.workspace"),
    ("workspace/runtime/workspaces/seed/subagents/tasks/task/work/agents/run/events.jsonl",
     "history:R08.agent_events"),
    ("runs/day/key/work/shared/blackboard.md", "OUT.workspace"),
    ("tasks/day/key/work/state.json", "json:R02.run_state"),
    ("workspace/runtime/workspaces/seed/subagents/run/task.json.lock", "lock:A01.subagent_task"),
    ("workspace/runtime/workspaces/seed/subagents/run/run.json", "json:A02.subagent_run"),
])
def test_owner_classes(path, label):
    assert classify("owners/local/main/" + path) == (LOCAL, label)


def test_cli_never_accepts_arbitrary_homes_or_output_directories(tmp_path):
    for path in ("~/.my-agent", "/private/tmp", str(tmp_path), str(SEALED / "fixture"),
                 str(SEALED) + "/.", str(SEALED.parent / "other-copy")):
        with pytest.raises(ValueError):
            census(path)
    with pytest.raises(ValueError):
        census(str(SEALED), owner="arbitrary-id")
    for name in ("../result.json", str(tmp_path / "out.json"), "a/b.json", ".json"):
        with pytest.raises(ValueError):
            write_result(name, "{}")


@pytest.mark.parametrize("kind", ["directory", "file", "hardlink", "root"])
def test_fresh_counter_rejects_links_or_replaced_home(kind):
    with fresh_sample() as (root, snapshot):
        outside = root.parent / "elsewhere"
        outside.mkdir()
        target = outside / "file"
        target.write_bytes(b"synthetic")
        if kind == "root":
            root.rename(root.parent / "old")
            root.mkdir()
        elif kind == "hardlink":
            os.link(target, root / "link")
        else:
            (root / "link").symlink_to(outside if kind == "directory" else target)
        with pytest.raises(ValueError):
            snapshot()
