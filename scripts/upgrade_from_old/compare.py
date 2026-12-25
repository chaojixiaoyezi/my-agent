"""逐一核对旧事件、模型输入、回送、调度统计，保留逐字段差异。"""

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path


def sha(item):
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def keyed(rows, key):
    return {r[key]: r for r in rows}


def fields(before, after):
    return sorted(
        k for k in before.keys() | after.keys() if k not in after or k not in before or before[k] != after[k]
    )


def changed(before, after):
    return {
        k: fields(row, after[k]) if k in after else ["missing"] for k, row in before.items() if row != after.get(k)
    }


def compare_thread(old, new):
    tracks = {}
    for key in ("usage", "tasks", "goals"):
        old_rows = Counter(map(sha, old[key]))
        new_rows = Counter(map(sha, new[key]))
        tracks[key] = [sum((old_rows - new_rows).values()), sum((new_rows - old_rows).values())]
    a, b = old["messages"], new["messages"]
    return {
        "title": old["title"] == new["title"],
        "prefix": a == b[: len(a)],
        "lost": list((Counter(a) - Counter(b)).elements()),
        "extra": len(b) - len(a),
        **tracks,
    }


def totals(old, new):
    diff = {}
    for day in sorted(old.keys() | new.keys()):
        delta = Counter(new.get(day, {}))
        delta.subtract(old.get(day, {}))
        diff[day] = dict(delta)
    return diff


def compare_user(old, new):
    threads = {}
    for tid, t in old["threads"].items():
        threads[tid] = compare_thread(t, new["threads"][tid]) if tid in new["threads"] else "missing"
    before_runs = old["journal"] if "journal" in old else old["history"]
    after_runs = new["journal"] if "journal" in new else new["history"]
    original = keyed(before_runs, "run_id")
    latest = keyed(after_runs, "run_id")
    jobs = keyed(new["jobs"], "job_id")
    after = [r for r in after_runs if r["run_id"] not in original]
    due = {}
    for job in old["jobs"]:
        hits = [r for r in after if r["job_id"] == job["job_id"]]
        due[job["name"]] = [
            {
                "trigger": r["trigger"],
                "status": r["status"],
                "scheduled": r["scheduled_for"],
                "expected": job["next_run_at"],
                "error": r["error_code"],
            }
            for r in hits
        ]
    return dict(
        read_errors=new["errors"],
        threads=threads,
        new_threads=sorted(new["threads"].keys() - old["threads"].keys()),
        order=old["order"] == new["order"],
        usage=totals(old["usage"], new["usage"]),
        helpers=changed(old["helpers"], new["helpers"]),
        background=changed(old["background"], new["background"]),
        final_bg={k: r["status"] for k, r in new["background"].items()},
        job_fields=changed(keyed(old["jobs"], "job_id"), jobs),
        history=changed(original, latest),
        history_order=[r["run_id"] for r in new["history"] if r["run_id"] in original]
        == [r["run_id"] for r in old["history"]],
        visible_history=len(new["history"]),
        repeated_history=len(after_runs) - len(latest),
        due=due,
        active=list(new["active"]),
        sent=changed(old["deliveries"]["sent"], new["deliveries"]["sent"]),
        pending=len(new["deliveries"]["pending"]),
        other=[key for key in ("group", "permission", "skills", "files", "memory") if old[key] != new[key]],
    )


def next_question(old, new, who):
    before = old["calls"]
    after = new["calls"]
    a = before[0]["tags"] if before else []
    b = after[0]["tags"] if after else []
    return dict(
        old=len(before),
        new=len(after),
        earlier=[t for t in b if t != who + "-verify"],
        missing=list((Counter(a) - Counter(b)).elements()),
        foreign=[t for t in b if not t.startswith(who + "-")],
        same_tags=a == b,
        same_messages=bool(before and after and before[0]["messages"] == after[0]["messages"]),
    )


def compare(root, snapshot, label):
    def load(stem):
        return json.loads((root / (stem + ".json")).read_bytes())

    old = load(snapshot + "-old")
    first = load(label + "-first")
    last = load(label + "-recover")
    orig = load(snapshot + "-old-next")
    now = load(label + "-next")
    feeds = [json.loads(line) for line in (root / (label + "-feishu.jsonl")).read_bytes().splitlines()]
    sent = Counter(r["uuid"] for r in feeds if r.get("accepted"))
    pid = load(snapshot)["pid"]
    cutoff = next(
        t
        for t, process, value, *rest in map(json.loads, (root / "processes.jsonl").read_bytes().splitlines())
        if process == pid and isinstance(value, int)
    )
    earlier = {
        r["uuid"]
        for line in (root / "feishu.jsonl").read_bytes().splitlines()
        if (r := json.loads(line)).get("accepted") and r["time"] < cutoff
    }
    result = {
        "sent": sent,
        "duplicates": [key for key, n in sent.items() if n > 1 or key in earlier],
        "model": Counter(row["tag"] for row in load(label + "-calls")),
        "by_owner": {},
    }
    for who, row in old.items():
        report = compare_user(row, last[who])
        q = next_question(orig[who], now[who], who)
        result["by_owner"][who] = {
            "old_to_new": report,
            "first": compare_user(row, first[who]),
            "restart": compare_user(first[who], last[who]),
            "next": q,
        }
        print(
            label,
            who,
            len(q["earlier"]),
            q["same_tags"],
            len(report["history"]),
            report["other"],
            Counter((h["trigger"], h["status"]) for runs in report["due"].values() for h in runs),
        )
    (root / (label + "-diff.json")).write_text(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    compare(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
