"""按真实文件事件中断接管。依次执行各段，沿用同一停机副本，最终逐行验真。"""

import json
import signal
import sys
import time
from collections import Counter
from hashlib import sha256
from pathlib import Path

from lab import PEOPLE, Lab, append, owner, save, wait_until
from record import limit

from agent_py_agent.agent.user_space import kept_files


def interrupt(lab, phase, target):
    who = phase == "user"
    directory = "/gateway/responses/"
    if who:
        ws = lab.home / "owners/providers/feishu/users/ou_red/workspace/runtime/workspaces"
        directory = str(next(ws.glob("*/conversations/guidance_input_index"))) + "/"
    log = lab.root / "cuts.jsonl"
    action = "os.remove" if target < 0 else "open"
    start = time.monotonic()
    lab.start(ready=False, cut=("--cut", action, directory, str(abs(target)), log))
    pid = lab.proc.pid
    result = {"phase": phase, "target": target, "pid": pid, "start": start}
    if who:
        wait_until(lambda: lab.proc.poll() is not None or lab.ready(), 130, 0.05)
        if lab.proc.poll() is None:
            result["ask"] = time.monotonic()
            try:
                result["rid"] = lab.submit("ou_red", "ou_red-cut-" + str(target))
            except OSError as exc:
                result["network"] = repr(exc)
    assert lab.proc.wait(timeout=165) == -signal.SIGKILL, pid
    result["exit"] = lab.stop()
    stop = json.loads(log.read_text().splitlines()[-1])
    assert stop[0] == pid and stop[3] == abs(target) and stop[1] == action
    result["seconds"] = round(stop[5] - start, 4)
    result["io_seconds"] = round(stop[5] - stop[6][0], 4)
    result["after_ask"] = "ask" in result and result["ask"] < stop[5]
    print(result, flush=True)
    append(lab.root / "cut-times.jsonl", result)


def check(lab):
    lab.start()
    for who in PEOPLE:
        assert lab.ask(who, who + "-after-cuts")["status"] == "done"
    statuses = {who: lab.control(who, "/status") for who in PEOPLE}
    cuts = list(map(json.loads, (lab.root / "cut-times.jsonl").read_bytes().splitlines()))
    turns = {row["rid"]: lab.request("ou_red", "/result/" + row["rid"]) for row in cuts if "rid" in row}
    save(lab.root / "cuts-queries.json", {"statuses": statuses, "turns": turns})
    assert lab.stop() == 0
    hashes = json.loads((lab.root / "enlarged.json").read_bytes())
    counts = {}
    for family, base, kind in (
        ("gateway_response", lab.home / "owners/local/main/workspace/runtime/services/gateway", "responses"),
        ("user_ws_guidance_input_index", owner(lab.home, "ou_red").home_dir, "guidance_input_index"),
    ):
        f = kept_files.FAMILIES[family]
        digests = hashes[kind]
        keys = Counter()
        changed = []
        with kept_files.read_connection(base, scope=f.scope) as db:
            for key, body in db.execute("SELECT key,body FROM kept_files WHERE family=?", (family,)):
                name = Path(key).name
                if name in digests:
                    keys[name] += 1
                    if sha256(f.plain(body)).hexdigest() != digests[name]:
                        changed.append(key)
        counts[family] = [len(keys), list(digests.keys() - keys.keys()), changed, [k for k, v in keys.items() if v > 1]]
        print(family, [len(keys), len(counts[family][1]), len(changed), len(counts[family][-1])])
    save(lab.root / "cuts-audit.json", counts)
    assert all(row == [20000, [], [], []] for row in counts.values())
    from compare import compare_user
    from inventory import collect

    collect(lab.root, "cuts-inventory")
    prior = json.loads((lab.root / "normal-old.json").read_bytes())
    after = json.loads((lab.root / "cuts-inventory.json").read_bytes())
    save(lab.root / "cuts-diff.json", {who: compare_user(prior[who], after[who]) for who in PEOPLE})


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, limit)
    signal.alarm(540)
    root = Path(sys.argv[1])
    assert (root / "enlarged.json").exists()
    lab = Lab(root, int(sys.argv[2]), python=root / "release/current/runtime/bin/python")
    with lab.peers():
        if sys.argv[3] == "check":
            check(lab)
        else:
            assert sys.argv[3] in ("gateway", "user")
            for n in sys.argv[4:]:
                interrupt(lab, sys.argv[3], int(n))
