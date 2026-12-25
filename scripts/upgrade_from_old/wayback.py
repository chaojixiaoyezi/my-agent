"""在已执行 export-back 的原路径上用 1208 续问，再用安装布局新版接续。"""

import json
import shutil
import sys
from pathlib import Path

from compare import compare_user
from inventory import ask_all, collect
from lab import PEOPLE, Lab, save
from mixed import resume_clock
from record import due_round


def read(root, name):
    return json.loads((root / (name + ".json")).read_bytes())


def check_requests(lab, previous):
    aged = read(lab.root, "aged")
    evidence = {}
    for who, request in zip(PEOPLE, aged, strict=True):
        row = {"aged": lab.request(who, "/result/" + request)}
        for label in previous:
            rid = read(lab.root, label + "-next")[who]["request"]
            if rid:
                row[label] = {
                    kind: lab.request(who, "/" + kind + "/" + rid)
                    for kind in ("result", "input-status")
                }
        evidence[who] = row
    return evidence


def compare(root, before, after):
    source, target = read(root, before), read(root, after)
    change = {who: compare_user(source[who], target[who]) for who in PEOPLE}
    save(root / (after + "-diff.json"), change)


def exercise(root, port, stage, previous):
    source = previous[-1]
    if stage == "back":
        lab = Lab(root, port)
        inventory = source + "-recover"
    elif stage == "again":
        from upgrade import install

        lab = Lab(root, port, python=install(root))
        inventory = source + "-after"
    else:
        raise ValueError(stage)
    resume_clock(lab, source)
    label = previous[0] + "-" + stage
    logs = {file: (root / file).stat().st_size for file in ("gateway.log", "feishu.jsonl")}
    collect(root, label + "-before")
    compare(root, inventory, label + "-before")
    old = read(root, label + "-before")
    with lab.peers():
        try:
            lab.start()
            save(root / (label + "-http.json"), check_requests(lab, previous))
            ask_all(lab, label)
            due_round(lab, old)
            save(root / (label + "-status.json"), {who: lab.control(who, "/status") for who in PEOPLE})
        finally:
            if lab.proc is not None:
                print("退出码", lab.stop())
            for name, offset in logs.items():
                with (root / name).open("rb") as stream:
                    stream.seek(offset)
                    (root / (label + "-" + name)).write_bytes(stream.read())
            save(root / (label + "-calls.json"), lab.calls)
    shutil.copy2(lab.clock, root / (label + ".clock"))
    collect(root, label + "-after")
    compare(root, label + "-before", label + "-after")


if __name__ == "__main__":
    _, base, port, stage, *previous = sys.argv
    exercise(Path(base), int(port), stage, previous)
