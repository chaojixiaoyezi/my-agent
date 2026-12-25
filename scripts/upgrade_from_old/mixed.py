"""在独立副本上用 1208 接着使用 1117 的历史，所有业务写入均走原网关。"""

import json
import shutil
import signal
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

from lab import PEOPLE, Lab, owner, save
from record import batch, due_round, ending, helper, limit, monitors, old_jobs

from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner
from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id


def relocate(source, lab, port):
    assert not (lab / "data").exists()
    # 只跳过绑定旧 inode 的观察与引导索引，让 1208 从原始确认日志重建。
    shutil.copytree(lab / "origin", lab / "data", symlinks=True, ignore=shutil.ignore_patterns(
        ".guidance-pending.sqlite3", ".guidance-pending.sqlite3-*",
        ".conversations-observations.sqlite3", ".conversations-observations.sqlite3-*",
    ))
    shutil.copy2(source / "aged.json", lab / "aged.json")
    pid = json.loads((source / "normal.json").read_bytes())["pid"]
    cutoff = next(t for t, process, rc, *rest in map(
        json.loads, (source / "processes.jsonl").read_bytes().splitlines()
    ) if process == pid and type(rc) is int)
    with (lab / "feishu.jsonl").open("xb") as out:
        for line in (source / "feishu.jsonl").read_bytes().splitlines(keepends=True):
            if json.loads(line)["time"] < cutoff:
                out.write(line)
    client = Lab(lab, port)
    changes = {}
    moved = {}
    for who in PEOPLE:
        root = owner(client.home, who).home_dir
        # 对话和后台线程必须同步平移，否则旧版只刷新当前线程，调度来源会落在两个家目录。
        before = _workspace_scope_id(source / "data" / root.relative_to(client.home))
        after = _workspace_scope_id(root)
        work = root / "workspace/runtime/workspaces"
        assert (work / before / "conversations").is_dir() and not (work / after).exists()
        old_root = source / "data" / root.relative_to(client.home)
        for path in (work / before / "conversations/threads").glob("*.json"):
            body = path.read_bytes()
            original = json.loads(body)
            assert original["owner_home"] == str(old_root)
            keys = {key for key, value in original.items() if str(old_root) in str(value)}
            assert keys <= {"owner_home", "cwd", "workspace_root", "runtime_workspace_roots"}
            updated = body.replace(str(old_root).encode(), str(root).encode())
            assert len(updated) == len(body)
            relative = path.relative_to(client.home)
            path.write_bytes(updated)
            shutil.copystat(lab / "origin" / relative, path)
            moved[str(relative)] = sorted(keys)
        (work / before).rename(work / after)
        changes[who] = [before, after]
    # 旧版校验分块的绝对目标。复制时等长平移路径，完成标记的文件时间和大小不变。
    gateway = "owners/local/main/workspace/runtime/services/gateway"
    old, new = (str(p / "data" / gateway / "requests/done").encode() + b"/" for p in (source, lab))
    assert len(old) == len(new)
    for folder in ("requests/terminal", "requests/done", "responses"):
        for path in (client.home / gateway / folder).glob("*.json"):
            body = path.read_bytes()
            if old in body:
                relative = path.relative_to(client.home)
                updated = body.replace(old, new)
                before, after = json.loads(body), json.loads(updated)
                target = after if folder == "responses" else after["terminal_response"]
                original = before if folder == "responses" else before["terminal_response"]
                assert target["chunk_stream_path"] == str(client.home / gateway / "requests/done" / (path.stem + ".chunks.jsonl"))
                target["chunk_stream_path"] = original["chunk_stream_path"]
                assert before == after
                path.write_bytes(updated)
                shutil.copystat(lab / "origin" / relative, path)
                moved[str(relative)] = body.count(old)
                assert path.stat().st_size == len(body)
                assert path.stat().st_mtime_ns == (lab / "origin" / relative).stat().st_mtime_ns
    save(lab / "relocated.json", {"workspaces": changes, "paths": moved})
    host = SimpleNamespace(
        home_paths=home_paths_with_owner(home_paths(client.home), owner(client.home, "main")), config=AgentConfig()
    )
    execute_model_profile_operation(
        host,
        "save_profile",
        {
            "profile_id": "00000000-0000-4000-8000-000000000001",
            "editing": True,
            "profile": {"api_base": client.peer + "/v1", "api_key": "synthetic"},
        },
    )


def ask(lab, who, name, actions=()):
    outcome = lab.ask(who, who + "-" + name, actions)
    assert outcome["status"] == "done", (who, name, outcome.get("error"))


def continue_threads(lab, who, *, first=1):
    for n in range(first, 4):
        ask(lab, who, f"continued{n}")
    assert lab.control(who, "/new 接续" + who)["ok"]
    ask(lab, who, "opened")


def use(lab, remaining):
    lab.start()
    if remaining:
        # 旧版返回受理未确认时，仅在本人能查到完成结果后接着问下一题，绝不重发。
        who, rid, first = remaining
        status = lab.request(who, "/input-status/" + rid)
        result = lab.request(who, "/result/" + rid)
        save(lab.root / ("checked-" + rid + ".json"), {"input": status, "result": result})
        assert result[0] == 200 and result[1]["status"] == "done"
        continue_threads(lab, who, first=int(first))
    else:
        batch(lab, continue_threads)
    ask(
        lab, "main", "tools08",
        [
            ("write_file", {"path": "catalog.txt", "content": "新一批书目"}),
            ("read_file", {"path": "catalog.txt"}),
            ("run_command", {"command": "awk 'BEGIN {for(i=0;i<16000;i++) print i,i*i}'"}),
        ],
    )
    status, memory = lab.request("ou_blue", "/client/memory", {
        "operation": "remember", "content": "书目归档按照入库日期排序", "limit": 1,
    })
    assert status == 200, (status, memory)
    assert lab.control("main", "/compact")["ok"]
    lab.ask("ou_gold", "ou_gold-helper08", [helper("ou_gold-daily")])
    lab.seen("ou_gold-daily-child", 55)
    due = next(j["next_run_at"] for j in old_jobs(lab, "main") if j["status"] == "active")
    _, job = next(item for item in monitors("main", due) if item[1]["name"] == "main-mon-every")
    job.update(name="main-mon-added", prompt="核对 [SYN:main-mon-added]")
    ask(lab, "main", "create08", [("schedule", job)])
    for action, expected in (("pause", "paused"), ("resume", "active")):
        current = next(j for j in old_jobs(lab, "main") if j["name"] == job["name"])
        ask(lab, "main", action + "08", [("schedule", {
            "action": action, "job_id": current["job_id"], "expected_version": current["version"],
        })])
        updated = next(j for j in old_jobs(lab, "main") if j["name"] == job["name"])
        assert updated["status"] == expected, updated
    assert lab.stop() == 0


def daily(lab, phase):
    lab.start()
    old = {who: {"jobs": old_jobs(lab, who)} for who in PEOPLE}
    due_round(lab, old)
    jobs = {who: old_jobs(lab, who) for who in PEOPLE}
    save(lab.root / (phase + ".json"), jobs)
    for who, rows in jobs.items():
        before = {j["job_id"]: j for j in old[who]["jobs"]}
        for row in rows:
            prior = before[row["job_id"]]
            print(row["name"], prior["run_count"], row["run_count"], row["last_run_status"])
            assert row["run_count"] == prior["run_count"] + (prior["status"] == "active")
            assert row["last_run_status"] == "done"
    if phase == "day2":
        lab.offline = True
        ask(lab, "ou_blue", "waiting08", [("send_message", {"message": "等待盘点回执"})])
    assert lab.stop() == 0
    shutil.copy2(lab.clock, lab.root / (phase + ".clock"))


def probe(root, port, snapshot):
    from inventory import ask_all, collect

    assert snapshot in ("normal", "crash")
    label = snapshot + "-old"
    assert not (root / "data").exists()
    shutil.copytree(root / snapshot, root / "data", symlinks=True)
    collect(root, label)
    lab = Lab(root, port)
    resume_clock(lab, "day2")
    with lab.peers():
        lab.start()
        ask_all(lab, label)
        save(root / (label + "-status.json"), {who: lab.control(who, "/status") for who in PEOPLE})
        assert lab.stop() == 0


def resume_clock(lab, phase):
    lab.set_clock(struct.unpack("d", (lab.root / (phase + ".clock")).read_bytes())[0])


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, limit)
    signal.alarm(540)
    _, base, port, phase, *args = sys.argv
    root = Path(base)
    if phase == "prepare":
        relocate(Path(args[0]), root, int(port))
    elif phase == "probe":
        probe(root, int(port), args[0])
    else:
        lab = Lab(root, int(port))
        with lab.peers():
            if phase == "use":
                use(lab, args)
            elif phase in ("day1", "day2"):
                if phase == "day2":
                    resume_clock(lab, "day1")
                daily(lab, phase)
            elif phase in ("normal", "crash"):
                resume_clock(lab, "day2")
                ending(lab, phase)
                shutil.copy2(lab.clock, root / (phase + ".clock"))
            else:
                raise ValueError(phase)
