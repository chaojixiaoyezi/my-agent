"""在混合旧盘副本上破坏八类旧库，保留其余文件和 WAL，用原接管流程验读。"""

import json
import sys
from pathlib import Path

from damage import CASES
from lab import Lab, owner, save
from mixed import resume_clock
from upgrade import clone, exercise, install


def sources(root):
    (work,) = (root / "workspace/runtime/workspaces").iterdir()
    conversations = work / "conversations"
    return {
        "threads": conversations / ".threads-thread-list.sqlite3",
        "dedupe": min((conversations / "messages").glob("*.dedupe.sqlite3")),
        "usage": min((conversations / "model_usage").glob("*-usage.sqlite3")),
        "wake": conversations / "wake_queue/task_responsibility.sqlite3",
        "gateway_history": conversations / ".gateway-history.sqlite3",
        "tokens": root / "memory_archive/tokens/myagent.sqlite3",
        "observations": work / ".conversations-observations.sqlite3",
        "guidance": conversations / ".guidance-pending.sqlite3",
    }


def run(root, port, case):
    assert case in ("broken", "half", "empty")
    label = "index-" + case
    clone(root, "normal", root / ("before-" + label))
    lab = Lab(root, port, python=install(root))
    resume_clock(lab, "normal")
    before = {}
    for who in ("main", "ou_red"):
        for name, path in sources(owner(lab.home, who).home_dir).items():
            assert path.is_file() and not path.is_symlink()
            size = path.stat().st_size
            with path.open("r+b") as stream:
                if case == "broken":
                    stream.write(CASES[case])
                else:
                    stream.truncate(size // 2 if case == "half" else 0)
            before[who + "/" + name] = [str(path.relative_to(lab.home)), size, path.stat().st_size]
    save(root / (label + "-damaged.json"), before)
    try:
        exercise(lab, "normal", label)
    finally:
        if lab.proc is not None:
            print("停服", lab.stop())
    inventory = json.loads((root / (label + "-recover.json")).read_bytes())
    print("重开后的读错误", {who: list(row["errors"]) for who, row in inventory.items()})


if __name__ == "__main__":
    _, base, port, case = sys.argv
    run(Path(base), int(port), case)
