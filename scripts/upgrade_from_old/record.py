"""只用目标版的客户端、模型工具和网关写盘。"""

import base64
import json
import os
import shutil
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from lab import PEOPLE, Lab, owner, save, wait_until

from agent_py_agent.agent.conversation.input_media import (
    import_input_media_bytes,
    owner_input_media_root,
)


def image(home, who):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    return import_input_media_bytes(png, owner_input_media_root(owner(home, who).home_dir), name=f"{who}.png")


def skill(lab, who):
    name = "inventory-" + who.replace("_", "-")
    body = f"---\nname: {name}\ndescription: 盘点{who}\nwhen_to_use: 核对盘点时\ntags: lab\n---\n\n核对每一本书。\n"
    if who == "oc_club":
        # 业务入口按个人绑定。群会话通过自己的工具尝试，保留宿主权限拒绝。
        lab.ask(who, who + "-skill", [("write_file", {"path": "skills/" + name + "/SKILL.md", "content": body})])
        return
    code, result = lab.request(
        who,
        "/client/business",
        {
            "action": "skills.create",
            "request_id": uuid.uuid4().hex,
            "idempotency_key": uuid.uuid4().hex,
            "params": {"skill_id": name, "body_markdown": body},
        },
    )
    print(who, "skill", code, str(result)[:170])


def script():
    return (
        "scripts",
        {
            "action": "register",
            "script_id": "ledger",
            "code": "import json\nprint(json.dumps({'result': sum(i*i for i in range(1000))}))\n",
            "descriptor": {
                "name": "盘点",
                "access_targets": [],
                "data_sources": [],
                "credential_refs": [],
                "io_contract": {"inputs": [], "outputs": ["result"]},
            },
        },
    )


def monitors(who, due):
    instant = datetime.fromtimestamp(due, tz=timezone.utc).isoformat()
    interval = {"schedule_kind": "every", "every_seconds": 86400, "anchor_at": instant}
    daily = {"schedule_kind": "cron", "cron": "0 0 * * *"}
    once = {"schedule_kind": "at", "at": instant}
    target = {"kind": "script", "asset_id": "ledger"}
    for name, fields in (
        ("daily", daily),
        ("every", interval),
        ("later", once),
        ("paused", interval),
        ("script", interval if who == "oc_club" else {**interval, "execution_target": target}),
    ):
        key = who + "-mon-" + name
        yield (
            "schedule",
            {
                "action": "create",
                "name": key,
                "prompt": f"核对 [SYN:{key}]",
                "timezone": "UTC",
                "delivery": {"mode": "local"},
                **fields,
            },
        )


def helper(key):
    return (
        "create_subagents",
        {"items": [{"goal": f"核对书目并回复结果 [SYN:{key}-child]", "description": "核对书目"}]},
    )


def settings(lab, who):
    print(lab.request(who, "/client/permissions", {"operation": "set", "mode": "auto"})[0])
    if who == PEOPLE[-1]:
        lab.control(who, "/group 监控 全群")
    print(
        lab.request(who, "/client/memory", {"operation": "remember", "content": "图书馆编号是" + who, "limit": 1})
    )
    skill(lab, who)


def steer(lab, who):
    tag = who + "-slow"
    lab.hold[tag] = threading.Event()
    rid = lab.submit(who, tag)
    lab.seen(tag)
    print("steer", lab.submit(who, who + "-steer"))
    try:
        lab.control(who, "/stop")
    finally:
        lab.hold[tag].set()
    print("status", lab.result(who, rid)["status"])


def old_store(lab, who):
    return json.loads((owner(lab.home, who).home_dir / "data/scheduler/store.json").read_text())


def old_jobs(lab, who):
    return list(old_store(lab, who)["jobs"].values())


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


def age(lab):
    # 老版本按当时的时钟自行写正文。停服后只补文件系统的修改时间。
    seconds = 9 * 86400
    lab.set_clock(-seconds)
    lab.start()
    ids = [lab.submit(who, who + "-aged") for who in PEOPLE]
    for who, rid in zip(PEOPLE, ids, strict=True):
        assert lab.result(who, rid)["status"] == "done"
    assert lab.stop() == 0
    lab.set_clock(0)
    (lab.root / "aged.json").write_text(json.dumps(ids))
    root = lab.home / "owners/local/main/workspace/runtime/services/gateway"
    for rid in ids:
        for folder in (
            "requests/done",
            "requests/terminal",
            "projection_state/terminal_complete",
            "input_receipts",
            "responses",
        ):
            for p in (root / folder).glob(rid + ".*"):
                stamp = p.stat().st_mtime_ns - seconds * 10**9
                os.utime(p, ns=(stamp, stamp))
        bind_aged(root, rid)


def bind_aged(root, rid):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.recovery import (
        mark_gateway_terminal_projection_complete,
    )

    # 文件时间是完成凭据的一部分，旧版按三份原件重新核验并记录，不手工拼标记。
    paths = gateway_paths_from_root(root)
    marker = root / "projection_state/terminal_complete" / (rid + ".json")
    stamp = marker.stat().st_mtime_ns
    instant = json.loads(marker.read_bytes())["updated_at"]
    raw = json.loads((paths.terminal / (rid + ".json")).read_bytes())
    now = time.time
    try:
        time.time = lambda: instant
        written = mark_gateway_terminal_projection_complete(paths, rid, raw["terminal_response"])
    finally:
        time.time = now
    assert written == marker
    os.utime(marker, ns=(stamp, stamp))


def beginning(lab, who):
    settings(lab, who)
    lab.ask(who, who + "-pic", extra={"input_media": [image(lab.home, who)]})
    lab.ask(who, who + "-early")
    lab.control(who, "/new 目录" + who)
    lab.ask(who, who + "-catalog")


def tools(lab, who):
    lab.ask(
        who,
        who + "-tool",
        [
            ("write_file", {"path": "sample.txt", "content": "资料" + who}),
            ("run_command", {"command": "printf 'test'"}),
            ("run_command", {"command": "printf 'finished'", "run_in_background": True}),
            ("run_command", {"command": "awk 'BEGIN {for(i=0;i<16000;i++) print i,i*i}'"}),
            (
                "remember",
                {
                    "action": "add",
                    "content": "图书馆编号是" + who,
                    "origin": "user_explicit",
                    "kind": "fact",
                    "subject_key": "library.number",
                },
            ),
            script() if who != "oc_club" else ("write_file", {"path": "ledger.py", "content": script()[1]["code"]}),
        ],
    )


def conversation(lab, who):
    if who != "main":
        lab.ask(who, who + "-send", [("send_message", {"message": "主动问候" + who})])
    lab.ask(who, who + "-sub", [helper(who)])
    lab.seen(who + "-child", 55)
    finish_conversation(lab, who)


def finish_conversation(lab, who):
    lab.control(who, "/goal 7d 盘点 核对图书")
    lab.control(who, "/goal pause")
    lab.control(who, "/new 停止" + who)
    lab.ask(who, who + "-qa")
    lab.ask(who, who + "-qb")
    lab.control(who, "/compact")
    steer(lab, who)
    lab.control(who, "/new 新书" + who)
    lab.ask(who, who + "-book")


def batch(lab, action):
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda who: action(lab, who), PEOPLE))


def record_history(lab, due, creating):
    def create(lab, who):
        lab.ask(who, who + "-schedules", list(monitors(who, due)))
        jobs = old_jobs(lab, who)
        assert len(jobs) == 5, (who, [j["name"] for j in jobs])
        print("创建", who, [(j["name"], j["next_run_at"]) for j in jobs])

    if creating:
        batch(lab, create)
    for turn in range(1, 4):

        def run(lab, who):
            jobs = [j for j in old_jobs(lab, who) if j["run_count"] < turn]
            if not jobs:
                return
            lab.ask(
                who,
                f"{who}-manual{turn}",
                [("schedule", {"action": "run_now", "job_id": j["job_id"]}) for j in jobs],
            )

        batch(lab, run)
        for who in PEOPLE:

            def check():
                ledger = old_store(lab, who)
                return not ledger["runs"] and all(
                    j["run_count"] >= turn and j["last_run_status"] for j in ledger["jobs"].values()
                )

            wait_until(check, 90, 0.25)
            print("结束", who, [(j["name"], j["run_count"], j["last_run_status"]) for j in old_jobs(lab, who)])

    def pause(lab, who):
        job = next(j for j in old_jobs(lab, who) if j["name"].endswith("-paused"))
        lab.ask(
            who,
            who + "-pause",
            [("schedule", {"action": "pause", "job_id": job["job_id"], "expected_version": job["version"]})],
        )
        lab.ask(who, who + "-last")

    batch(lab, pause)


def ending(lab, mode):
    from agent_py_agent.agent.tooling.process_session_store import (
        ProcessSessionStore,
        process_session_store_root,
    )

    # 旧版确认日志与 inode 绑定，两次停机之间沿用原盘，只在停机点复制。
    assert (lab.root / "aged.json").is_file() and not (lab.root / mode).exists()
    lab.start()
    actor = "main" if mode == "normal" else "ou_red"
    root = owner(lab.home, actor).home_dir
    store = ProcessSessionStore(process_session_store_root(root, root))
    tag = f"{actor}-collect-{mode}"
    process = "exec /usr/bin/curl --max-time 150 -fsS " + lab.peer + "/audit-input?batch=" + tag
    if mode == "crash":
        # 飞书成员的命令没有回环 HTTP 权限。跟踪刚才亲自写下的文件。
        process = "exec /usr/bin/tail -f sample.txt"
        tag = actor + "-follow"
    lab.ask(actor, tag, [("run_command", {"command": process, "run_in_background": True})])
    if mode == "normal":
        assert lab.collecting.wait(10)
    records, errors = store.list_records()
    running = [r for r in records if r["status"] == "running"]
    assert len(running) == 1 and not errors, (errors, [r["status"] for r in records])
    receipt = {
        "actor": actor,
        "pid": lab.proc.pid,
        "session": running[0]["session_id"],
        "background_pid": running[0]["pid"],
    }
    try:
        freeze(lab, mode, receipt)
    finally:
        if mode == "crash":
            from agent_py_agent.agent.tooling.process_session_cleanup import stop_process_session

            stop_process_session(store, running[0])
        lab.release.set()
    wait_until(lambda: all(r["status"] != "running" for r in store.list_records()[0]), 30, 0.2)
    save(lab.root / (mode + ".json"), receipt)
    print(mode, receipt)


def freeze(lab, mode, receipt):
    if mode == "crash":
        tags = ("ou_blue-mon-every", "ou_gold-extra-child", "ou_red-interrupt")
        lab.hold.update({key: threading.Event() for key in tags})
        job = next(j for j in old_jobs(lab, "ou_blue") if j["name"] == tags[0])
        lab.ask("ou_blue", "ou_blue-crash-run", [("schedule", {"action": "run_now", "job_id": job["job_id"]})])
        lab.submit("ou_gold", "ou_gold-crash-sub", [helper("ou_gold-extra")])
        receipt["request"] = lab.submit("ou_red", tags[2])
        calls = {tag: lab.seen(tag, 45)["id"] for tag in tags}
        returned = {json.loads(line) for line in (lab.root / "returns.jsonl").read_text().splitlines()}
        assert not returned.intersection(calls.values())
        receipt["in_flight"] = calls
        assert lab.stop(kill=True) == -signal.SIGKILL
    else:
        assert lab.stop() == 0
    # 后台命令等副本冻结以后才收尾。
    snapshot = lab.root / mode
    shutil.copytree(lab.home, snapshot, symlinks=True)


def limit(signum, frame):
    raise TimeoutError("演练单段墙钟已到")


def main():
    signal.signal(signal.SIGALRM, limit)
    signal.alarm(540)
    assert sys.argv[3] in {"base", "normal", "crash", "history", "schedules"}
    lab = Lab(sys.argv[1], int(sys.argv[2]))
    due = (int(time.time()) // 86400 + 1) * 86400
    with lab.peers():
        if sys.argv[3] in ("normal", "crash"):
            ending(lab, sys.argv[3])
            return
        if sys.argv[3] == "base":
            lab.seed()
            age(lab)
            lab.start()
            batch(lab, beginning)
            for who in PEOPLE:
                tools(lab, who)
            batch(lab, conversation)
            assert lab.stop() == 0
            return
        lab.start()
        record_history(lab, due, sys.argv[3] == "schedules")
        lab.offline = True
        lab.ask("ou_red", "ou_red-pending", [("send_message", {"message": "待送达ou_red"})])
        assert lab.stop() == 0


if __name__ == "__main__":
    main()
