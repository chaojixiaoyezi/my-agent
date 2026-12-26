"""按同一份任务分配表生成对话、运行包和运行库。仅在隔离进程中导入目标树。"""

import csv
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path

from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.models import (
    ConversationThread,
    MessageLogEntry,
    ThreadTaskLink,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.curator_models import (
    MemoryCuratorConfig,
    MemoryCuratorState,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.agent.user_space.runtime_paths import _workspace_scope_id
from agent_py_agent.agent.user_space.task_title import prompt_fingerprint
from scripts.prod_scale_fixture.files import _write_json
from scripts.prod_scale_fixture.remap import identity

from .seed import people


# 函数用途: 规格表按会话数等比例取整，满表的模型记录不随规模变化。
def sizes(conversations):
    with Path(__file__).with_name("history_sizes.tsv").open(encoding="utf-8") as file:
        rows = list(csv.reader(file, delimiter="\t"))[1:]
    unit = int(rows[0][1])
    return {name: int(one) if one == ten else (int(one) * conversations + unit // 2) // unit
            for name, one, ten in rows}


# 函数用途: 分给每个飞书用户约千分之五的对话和执行历史，余量和满表都放入被测主用户。
def partition(total):
    others = Counter()
    for i, user in enumerate(people()):
        part = dict.fromkeys(total, 0)
        for key in ("conversations", "task_records", "run_folders", "task_runs", "attempts", "tool_operations"):
            part[key] = total[key] // 200
        part["finished_monitor_rounds"] = int(i < total["finished_monitor_rounds"] // 10)
        others.update(part)
        yield OwnerIdentity.provider_user("feishu", user), part
    yield OwnerIdentity.local_main(), {key: n - others[key] for key, n in total.items()}


# 函数用途: 日期覆盖过去四十天，最近一条也为三小时前，留足完成与退避时间。
def moment(now, i, n):
    return now - 40 * 86400 + i * (40 * 86400 - 3 * 3600) / max(n - 1, 1)


# 函数用途: 生成产品使用的带时区时间戳。
def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


# 函数用途: 复用放大器的副本身份，再压回目标字段需要的固定宽度。
def digest(source, replica, width):
    return hashlib.sha256(identity(source, replica + 1).encode()).hexdigest()[:width]


# 函数用途: 运行目录按完整任务号重新计算，不能沿用旧目录名。
def leaf(task_id):
    return hashlib.sha256(task_id.encode()).hexdigest()[:24]


# 函数用途: 文件时间也使用历史时间，避免把每条旧记录当作刚写的新数据。
def write_json(path, body, stamp):
    _write_json(path, body)
    os.utime(path, (stamp, stamp))


@dataclass(frozen=True)
class Template:
    index: dict
    state: dict
    workspace: dict

    # 函数用途: 以一次已完成的读文件调用定位真实运行包，保留原文、输出指纹和版本字段。
    @classmethod
    def read(cls, owner):
        with (owner / "blobs/tool_outputs/index.jsonl").open(encoding="utf-8") as stream:
            entry = next(row for row in map(json.loads, stream) if row["tool"] == "read_file" and row["ok"])
        work, = (owner / "runs").glob("*/" + leaf(entry["task_id"]) + "/work")
        state = json.loads((work / "state.json").read_bytes())
        ws = json.loads((work / "run_workspace.json").read_bytes())
        if state["status"] != "DONE" or ws["prompt_fingerprint"] != prompt_fingerprint("请确认"):
            raise ValueError(f"运行包没有匹配已完成的种子请求 {work}")
        return cls(entry, state, ws)


@dataclass(frozen=True)
class Task:
    thread: str
    key: str
    stamp: float
    run: str
    folder: Path | None

    # 函数用途: 根执行和委派执行的各表共享同一组身份。
    def name(self, kind, child=0):
        return f"{kind}-{int(self.stamp)}-{digest(self.key + kind, child, 64)}"


# 函数用途: 在所有日期上均匀选出指定数目的条目，保证有运行包的任务一定有运行行。
def spread(items, count):
    return [items[i * len(items) // count] for i in range(count)]


# 函数用途: 先确定完整关联，再分别写文件和表，各渠道的身份完全隔离。
def task_plan(owner, amount, now, source):
    n = amount["task_records"]
    runs = set(spread(range(n), amount["task_runs"]))
    folders = set(spread(sorted(runs), amount["run_folders"]))
    base = owner.owner_id + "/" + source.index["task_id"]
    threads = ["thread-" + digest("thread/" + base, i, 16) for i in range(amount["conversations"])]
    for i in range(n):
        stamp = moment(now, i, n)
        key = "gwreq-msg-" + digest(base, i, 32)
        date = datetime.fromtimestamp(stamp).date().isoformat()
        folder = owner.home_dir / "runs" / date / leaf(key) if i in folders else None
        # 数据库执行身份保留完整摘要。只有产品有固定宽度的文件名才截短。
        run = f"taskrun-{int(stamp)}-{digest('run/' + base, i, 64)}" if i in runs else ""
        yield Task(threads[i * len(threads) // n], key, stamp, run, folder)


# 函数用途: 每个归档工作目录单独保留工具索引，避免把几万行都挤进当前索引。
def write_run(owner, store, task, source):
    work = task.folder / "work"
    at = iso(task.stamp)
    output = owner.home_dir / "tasks" / at[:10] / task.key / "output"
    output.mkdir(parents=True)
    (task.folder / "output").mkdir(parents=True)
    ws = dict(source.workspace, request_id=task.key, run_id=task.key, task_id=task.key, updated_at=at,
              owner_id=owner.owner_id, owner_home=str(owner.home_dir), task_root=str(task.folder),
              task_link_store=str(store.storage.root.relative_to(owner.home_dir)), work_dir=str(work),
              output_dir=str(task.folder / "output"),
              delivery_contract=dict(source.workspace["delivery_contract"], task_workspace={"output_dir": str(output)}))
    state = dict(source.state, primary_run_id=task.key, task_id=task.key, updated_at=iso(task.stamp + 1))
    call = "call_" + digest(task.key, 0, 32)
    index = dict(source.index, task_id=task.key, run_id=task.key, request_id=task.key,
                 conversation_request_id=task.key, attempt_id=task.name("attempt"), created_at=at, call_id=call,
                 scoped_call_id=task.key + ":" + call, turn_id=task.key + ":model:1:after-tools:0:" + call[5:])
    write_json(work / "run_workspace.json", ws, task.stamp)
    write_json(work / "state.json", state, task.stamp + 1)
    write_json(work / "blobs/tool_outputs/index.jsonl", index, task.stamp)


# 函数用途: 通过原会话存储发布线程及列表索引，任务与消息采用相同的链接和时间顺序。
def conversations(owner, tasks, source):
    home = owner.home_dir
    root = home / "workspace/runtime/workspaces" / _workspace_scope_id(home) / "conversations"
    store = ConversationStore(root)
    local = owner.identity == OwnerIdentity.local_main()
    user = "local-agent" if local else owner.identity.owner_id
    channel = "chat" if local else "feishu"
    counts = Counter()
    threads = []
    for tid, group in groupby(tasks, key=lambda t: t.thread):
        members = list(group)
        log = store.storage.message_path(tid)
        with log.open("x", encoding="utf-8") as messages:
            for task in members:
                if task.folder:
                    write_run(owner, store, task, source)
                    counts["run_folders"] += 1
                link = ThreadTaskLink(tid, task.key, "请确认", status="completed", created_at=task.stamp,
                                      task_path=str(task.folder) if task.folder else "")
                write_json(store.storage.task_path(task.key), link.to_dict(), task.stamp + 1)
                counts["task_records"] += 1
                for j, (role, content) in enumerate((("user", "请确认"), ("assistant", "合成回合已完成。"))):
                    msg = MessageLogEntry("msg-" + digest(task.key, j, 16), tid, role, content, channel,
                                          created_at=task.stamp + j, metadata={"conversation_request_id": task.key})
                    messages.write(json.dumps(msg.to_dict(), ensure_ascii=False) + "\n")
        last = members[-1]
        os.utime(log, (last.stamp + 1, last.stamp + 1))
        thread = ConversationThread(tid, user, owner_id=owner.owner_id, owner_home=str(home),
                                    title="确认", status="archived", task_ids=tuple(t.key for t in members),
                                    last_user_message_id="msg-" + digest(last.key, 0, 16),
                                    last_user_request_id=last.key, created_at=members[0].stamp, updated_at=last.stamp + 1)
        path = store.storage.thread_path(tid)
        history = task_history.history_root(path)
        for start in range(0, len(members), task_history.PAGE_SIZE):
            page = start // task_history.PAGE_SIZE
            write_json(history / "pages" / f"{page}.json",
                       thread.task_ids[start:start + task_history.PAGE_SIZE], thread.updated_at)
        for pos, key in enumerate(thread.task_ids):
            write_json(history.joinpath(*task_history._member_parts(key)), {"task_id": key, "position": pos},
                       thread.updated_at)
        write_json(history / "index.json", {"version": 1, "count": len(members), "generation": 0,
                                           "incomplete": False}, thread.updated_at)
        threads.append((path, replace(thread, task_history_version=1)))
        counts["conversations"] += 1
    # 历史线程均已归档，空绑定表让网关知道没有当前会话，不必在首问全量重建。
    kept_files.write(store.storage.bindings_path, b"{}", mtime_ns=int(tasks[-1].stamp * 1e9))
    index = store.threads._get_read_index()
    # 新库首次开启表要在外层事务之前，后续按批写入，避免每个任务单独刷盘。
    kept_files.active_ref(threads[0][0])
    index._rt_active(write=True)
    for offset in range(0, len(threads), 256):
        with kept_files.transaction(home, scope="user"):
            for path, thread in threads[offset:offset + 256]:
                kept_files.write(path, json.dumps(thread.to_dict()).encode(),
                                 mtime_ns=int(thread.updated_at * 1e9))
                index.publish(path)
    return root, counts


# 函数用途: 记录已处理的最后一条消息及已审核候选的水位，不能把全部历史消息留成待处理输入。
def finish_curator(owner, tasks, count):
    cursors = {task.thread: "msg-" + digest(task.key, 1, 16) for task in tasks}
    stamp = tasks[-1].stamp + 2
    at = iso(stamp)
    local = datetime.fromtimestamp(stamp)
    finalized = local.date() - timedelta(days=int(local.hour < MemoryCuratorConfig().daily_finalize_hour))
    state = MemoryCuratorState(last_processed_message_id=cursors[tasks[-1].thread], per_thread_cursors=cursors,
                               last_success_at=at, last_run_at=at, processed_count=2 * len(tasks), candidate_count=count,
                               last_daily_finalize_date=finalized.isoformat(),
                               candidate_scan_cursor={"scan_active": False, "last_at": at})
    write_json(owner.home_dir / "memory/curator/state.json", state.to_dict(), stamp)
