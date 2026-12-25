"""使用停机副本原路径跑完首次接管、正常重启与强杀重启。"""

import hashlib
import json
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from inventory import ask_all, collect
from lab import PEOPLE, Lab, owner, save, wait_until
from record import limit, old_store

from agent_py_agent.agent.user_space import kept_files, storage_control


def install(root):
    prefix = root / "release"
    runtime = prefix / "releases/new/runtime"
    launcher = runtime / "bin/python"
    if not launcher.exists():
        venv = Path(sys.prefix)
        (runtime / "bin").mkdir(parents=True)
        shutil.copy2(venv / "pyvenv.cfg", runtime / "pyvenv.cfg")
        (runtime / "lib").symlink_to(venv / "lib")
        # 进程清单按内核映像路径归属版本，指向外部 venv 的软链会被识别为无关进程。
        shutil.copy2(sys.executable, launcher)
        (runtime / "my-agent-release.json").write_text("{}")
        (prefix / "current").symlink_to(runtime.parent)
    return launcher


def clone(root, snapshot, prior):
    # 绝对引用、所有者目录及工作区散列必须维持原位。
    assert root.is_absolute() and (root / "aged.json").is_file()
    assert snapshot in ("normal", "crash") and (root / snapshot / "owners/local/main/runtime.db").is_file()
    assert prior.parent == root and not prior.exists()
    data = root / "data"
    if data.exists():
        data.rename(prior)
    if sys.platform == "darwin":
        subprocess.run(["/bin/cp", "-cpR", root / snapshot, data], check=True)
    else:
        shutil.copytree(root / snapshot, data, symlinks=True)


def progress(home):
    with storage_control.snapshot(home, readonly_shm=True) as db:
        return storage_control.read(db, "progress", {}) if db is not None else {}


def old_files(home):
    catalog = {}
    for f in kept_files.FAMILIES.values():
        roots = (
            [home / "owners/local/main/workspace/runtime/services/gateway"]
            if f.scope == "gateway"
            else [owner(home, person).home_dir for person in PEOPLE]
        )
        names = {}
        for root in roots:
            for directory in root.glob("/".join(f.relative_dir)):
                for p in directory.glob("*"):
                    if f.matches_name(p.name) and p.is_file():
                        names[str(p.relative_to(home))] = hashlib.sha256(p.read_bytes()).hexdigest()
        catalog[f.name] = names
    return catalog


def adoption(home):
    observed = {}
    gateway = home / "owners/local/main/workspace/runtime/services/gateway"
    for who in (*PEOPLE, "gateway"):
        root = gateway if who == "gateway" else owner(home, who).home_dir
        observed[who] = [
            f.name
            for f in kept_files.FAMILIES.values()
            if (who == "gateway") == (f.scope == "gateway") and kept_files.is_family_marked(root, f)
        ]
    return {"progress": progress(home), "families": observed}


def due_round(lab, old):
    (due,) = {j["next_run_at"] for row in old.values() for j in row["jobs"] if j["status"] != "paused"}
    print("目标到期", due, flush=True)
    lab.set_clock(due - time.time() + 5)

    def done():
        for who in PEOPLE:
            ledger = old_store(lab, who)
            if ledger["runs"] or any(
                j["last_run_at"] < due for j in ledger["jobs"].values() if j["status"] != "paused"
            ):
                return False
        return True

    wait_until(done, 145, 0.5)


def questions(lab, label):
    ask_all(lab, label)
    q = json.loads((lab.root / (label + "-next.json")).read_bytes())
    checks = {}
    for origin, record in q.items():
        rid = record["request"]
        if rid:
            guest = "ou_red" if origin == "ou_blue" else "ou_blue"
            code, data = lab.request(guest, "/result/" + rid)
            checks[origin] = {"as": guest, "code": code, "value": data}
    save(lab.root / (label + "-isolation.json"), checks)
    return q


def readback(lab, q):
    saved = {}
    for who, rid in zip(PEOPLE, json.loads((lab.root / "aged.json").read_bytes()), strict=True):
        now = q[who]["request"]
        saved[who] = {"aged": lab.request(who, "/result/" + rid)}
        if now:
            saved[who]["recent"] = lab.request(who, "/result/" + now)
    return saved


def exercise(lab, snapshot, label):
    old = json.loads((lab.root / (snapshot + "-old.json")).read_bytes())
    save(lab.root / (label + "-imports.json"), old_files(lab.home))
    start_log = (lab.root / "gateway.log").stat().st_size
    start_feishu = (lab.root / "feishu.jsonl").stat().st_size
    stages = []
    with lab.peers():
        for step in ("first", "restart", "recover"):
            point = label + "-" + step
            start = time.monotonic()
            lab.start()
            stage = {"step": step, "pid": lab.proc.pid, "ready_seconds": round(time.monotonic() - start, 3)}
            print(point, stage, flush=True)
            if step == "first":
                q = questions(lab, label)
                try:
                    due_round(lab, old)
                except AssertionError as exc:
                    stage["due_error"] = str(exc)
                    print("到期未全结算", str(exc), flush=True)
            stage["http"] = readback(lab, q)
            stage["exit"] = lab.stop(kill=step == "restart")
            if step == "restart":
                assert stage["exit"] == -signal.SIGKILL
            elif stage["exit"] != 0:
                print("停服未排空", stage["exit"], flush=True)
            stage["elapsed"] = round(time.monotonic() - start, 3)
            stages.append(stage)
            save(lab.root / (label + "-stages.json"), stages)
            if step != "restart":
                stage["adoption"] = adoption(lab.home)
                save(lab.root / (label + "-stages.json"), stages)
                collect(lab.root, point)
            # 强杀之后不先用离线读者打开数据库，跨进程恢复由下一次网关启动承担。
    for filename in ("gateway.log", "feishu.jsonl"):
        with (lab.root / filename).open("rb") as f:
            f.seek(start_log if filename == "gateway.log" else start_feishu)
            (lab.root / (label + "-" + filename)).write_bytes(f.read())
    save(lab.root / (label + "-calls.json"), lab.calls)


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, limit)
    signal.alarm(545)
    _, base, port, snapshot, layout, label = sys.argv
    root = Path(base)
    assert layout in {"installed", "source"}
    clone(root, snapshot, root / ("before-" + label))
    python = install(root) if layout == "installed" else sys.executable
    exercise(Lab(root, int(port), python=python), snapshot, label)
