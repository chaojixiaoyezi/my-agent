"""在强杀盘截断一条已发布的待执行唤醒，其余工作与对照组走同一条路。"""

import json
import sys
from pathlib import Path

from lab import Lab, save
from mixed import resume_clock
from upgrade import clone, exercise, install, old_files


def run(root, port, label):
    clone(root, "crash", root / ("before-" + label))
    lab = Lab(root, port, python=install(root))
    resume_clock(lab, "crash")
    paths = old_files(lab.home)
    (path,) = paths["user_ws_wake_normal"]
    wake = lab.home / path
    original = wake.read_bytes()
    signal = json.loads(original)
    (receipt,) = (key for key in paths["user_ws_wake_dedupe"]
                  if json.loads((lab.home / key).read_bytes()).get("wake_signal_id") == wake.stem)
    record = json.loads((lab.home / receipt).read_bytes())
    assert record["signal"] == signal and record["phase"] == "published"
    wake.write_bytes(original[:len(original) // 2])
    save(root / (label + "-damaged.json"), {
        "target": path, "ledger": receipt, "id": wake.stem, "root": signal["root_task_id"], "length": len(original),
    })
    try:
        exercise(lab, "crash", label)
    finally:
        if lab.proc is not None:
            print("停服", lab.stop())


if __name__ == "__main__":
    _, base, port, label = sys.argv
    run(Path(base), int(port), label)
