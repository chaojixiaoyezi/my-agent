"""从旧盘取原文，用新版业务读者在接管后的停服副本上逐页、逐代和逐轮复核。"""

import json
import shutil
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from lab import PEOPLE, owner, save

from agent_py_agent.agent.conversation.display_archive import read_display_archive_page
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.observability.task_call_retention import (
    _read_round_rows,
    _round_index,
    read_task_metadata,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner


def conversations(root):
    (work,) = (root / "workspace/runtime/workspaces").iterdir()
    return work / "conversations"


def display(root, store, counts):
    for path in (conversations(root) / "display_archives").glob("*/manifest.json"):
        ref = json.loads(path.read_bytes())
        rows = 0
        for index in range(ref["page_count"]):
            expected = json.loads(path.with_name(f"{index}.json").read_bytes())
            page = read_display_archive_page(store, ref, index)
            assert page["reference"] == ref and page["rows"] == expected["rows"], path
            rows += len(page["rows"])
            counts["pages"] += 1
        assert rows == ref["row_count"]
        counts["manifests"] += 1
        counts["rows"] += rows


def compact(root, store, paths, counts):
    from agent_py_agent.agent.conversation.compact_checkpoint import (
        _cold_payload_bytes,
        iter_committed_compact_checkpoints,
    )

    agent = SimpleNamespace(home_paths=paths)
    threads, errors = store.threads.list_report(limit=0)
    assert not errors, errors
    ledger = {}
    for thread in threads:
        for record in iter_committed_compact_checkpoints(agent, thread):
            ledger[record["checkpoint_id"]] = record
    refs = set()
    for path in (root / "compact/conversations").glob("*.jsonl"):
        for line in path.read_bytes().splitlines():
            prior = json.loads(line)
            current = ledger[prior["checkpoint_id"]]
            assert all(current[k] == v for k, v in prior.items()), path
            counts["checkpoints"] += 1
            if ref := prior.get("operation_evidence_ref"):
                evidence = root / "compact/evidence" / prior["thread_id"] / ref["ref"]
                # 1208 已有分段存储。按旧引用的长度和摘要核实读出的正文。
                body = _cold_payload_bytes(current["operation_evidence"])
                assert len(body) == ref["byte_length"] and sha256(body).hexdigest() == ref["sha256"], path
                refs.add(evidence)
    counts["evidence"] = len(refs)
    counts["loose_evidence"] = sum(item.is_file() for item in refs)


def telemetry(root, current):
    items = {}
    with _round_index(current) as db:
        for path in (root / "data/telemetry/task_calls").glob("*.json"):
            prior = json.loads(path.read_bytes())
            row = read_task_metadata(current, prior["task_id"], owner_id=prior["owner_id"])
            assert row is not None, path
            frames = [json.loads(line) for line in path.with_suffix(".rounds.jsonl").read_bytes().splitlines()]
            expected = [frame["row"] for frame in frames if frame["sequence"]]
            actual = list(_read_round_rows(current, db, row))
            items[prior["task_id"]] = {
                "metadata": row, "rounds": actual, "frames": len(frames),
                "same_loose": row == prior, "loose_prefix": actual[:len(expected)] == expected,
            }
    return items


def record(lab, source):
    home = lab / ("inspect-old-" + source) / "data"
    shutil.copytree(lab / source, home, symlinks=True)
    result = {}
    for who in PEOPLE:
        root = owner(home, who).home_dir
        result[who] = telemetry(root, root)
        print(who, len(result[who]))
    save(lab / (source + "-old-telemetry.json"), result)


def run(lab, source, label):
    from agent_py_agent.agent.user_space import kept_files

    home = lab / ("inspect-" + label) / "data"
    shutil.copytree(lab / ("post-" + label), home, symlinks=True)
    prior = json.loads((lab / (source + "-old-telemetry.json")).read_bytes())
    result = {}
    details = {}
    with kept_files.writable_process_scope(False):
        for who in PEOPLE:
            before = owner(lab / source, who).home_dir
            now = owner(home, who)
            paths = home_paths_with_owner(home_paths(home), now)
            store = ConversationStore(conversations(now.home_dir), initialize=False)
            counts = Counter()
            display(before, store, counts)
            compact(before, store, paths, counts)
            details[who] = telemetry(before, now.home_dir)
            assert details[who].keys() == prior[who].keys()
            for key, old in prior[who].items():
                latest = details[who][key]
                counts["tasks"] += 1
                counts["frames"] += old["frames"]
                counts["rounds"] += len(old["rounds"])
                counts["changed"] += old["metadata"] != latest["metadata"]
                counts["loose_diff"] += not old["same_loose"]
                counts["loose_prefix"] += old["loose_prefix"]
                counts["changed_rounds"] += old["rounds"] != latest["rounds"]
            print(who, dict(counts))
            result[who] = counts
        kept_files.close_connections()
    save(lab / (label + "-archives.json"), result)
    save(lab / (label + "-telemetry.json"), details)


if __name__ == "__main__":
    _, base, source, label = sys.argv
    if label == "record":
        record(Path(base), source)
    else:
        run(Path(base), source, label)
