"""用两个 Git 快照与本机脚本模型测量同一 owner 的请求前缀。

在仓库根目录用开发环境的 Python 3.14 执行本文件。默认串行导出并执行四组，
打印证据目录。--analyze --root 该目录 可离线复核，--rev 九位提交号 / --channel 可限定单组。
raw 是原始 POST，index.jsonl 是到达顺序，diff.jsonl 和 stats.json 是逐笔与汇总。
wire 保留请求键序，front 模拟 system、tools、历史，history 只保留模型和消息。
三个口径都保留内容及内部顺序，分母按字节加权，local 只查当前会话。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from bisect import bisect_left, insort
from contextlib import nullcontext
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

REVISIONS = ("b4f5fbac0", "d50edfe6c")
CHANNELS = ("chat", "feishu")
SWITCH = 15


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def run_version(root, rev, channel, sessions, turns):
    base = root / rev
    src = base / "src"
    if not src.exists():
        src.mkdir(parents=True)
        with subprocess.Popen(["git", "archive", rev, "agent_py_agent"], stdout=subprocess.PIPE) as proc:
            subprocess.run(["tar", "-xf", "-", "-C", src], stdin=proc.stdout, check=True)
        if proc.returncode:
            raise RuntimeError("git archive 失败")
    directory = base / channel
    directory.mkdir()
    for name in ("home", "agent", "tmp", "raw"):
        (directory / name).mkdir()
    env = dict(
        HOME=str(directory / "home"),
        MY_AGENT_HOME=str(directory / "agent"),
        TMPDIR=str(directory / "tmp"),
        PYTHONPATH=str(src),
        PYTHONHASHSEED="0",
        PATH="/usr/bin:/bin:/usr/sbin:/sbin:" + str(Path(sys.executable).parent),
        LANG="en_US.UTF-8",
        NO_PROXY="*",
        PYTHONNOUSERSITE="1",
    )
    subprocess.run(
        [
            "nice",
            "-n",
            "10",
            sys.executable,
            "-u",
            str(Path(__file__).resolve()),
            "--worker",
            channel,
            "--sessions",
            str(sessions),
            "--turns",
            str(turns),
        ],
        env=env,
        cwd=directory,
        check=True,
    )


def model_reply(payload, text, tool=None):
    message = {"role": "assistant", "content": text}
    if tool:
        name, args, key = tool
        message["tool_calls"] = [
            {"id": key, "type": "function", "function": {"name": name, "arguments": encode(args).decode()}}
        ]
    incoming = len(encode(payload)) // 3
    outgoing = len(encode(message)) // 3
    return {
        "id": "chatcmpl-cx",
        "object": "chat.completion",
        "model": payload["model"],
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}],
        "usage": {"prompt_tokens": incoming, "completion_tokens": outgoing, "total_tokens": incoming + outgoing},
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        wire = self.server.wire
        data = self.rfile.read(int(self.headers["Content-Length"]))
        result = encode(wire.respond(data))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)


class Script:
    def __init__(self):
        self.index = 0
        self.background = False
        self.lock = threading.Lock()

    def respond(self, data):
        with self.lock:
            return self.record(data)

    def record(self, data):
        self.index += 1
        n = self.index
        Path(f"raw/{n:04d}.json").write_bytes(data)
        payload = json.loads(data)
        names = [tool["function"]["name"] for tool in payload.get("tools", [])]
        tool = None
        text = f"第{self.turn}轮记录完毕。"
        if names == ["my_agent_capability_probe"]:
            nonce = re.search(r"nonce ([0-9a-f]+)", data.decode())
            # 新版还会验证不在声明表中的工具名，此次调用只在协议探针中应答。
            off_list = f"my_agent_unlisted_probe_{nonce[1]}"
            args = {"nonce": nonce[1]}
            if "nested_nonce" in data.decode():
                args["detail"] = dict(nested_nonce=nonce[1], nested_list=[], nested_map={})
            tool = (off_list if off_list in data.decode() else names[0], args, f"probe_{n}")
            kind = "探针"
        elif str(payload["messages"][-1]["content"]).startswith(
            ("You maintain a conversation summary", "Direct factual archival only")
        ) or str(payload["messages"][0]["content"]).startswith("你是会话摘要助手"):
            kind = "压缩"
            text = (
                f"User requirements\n按批核对至第{self.turn - 1}轮。\nKey files\nnote-{self.label}.txt\n"
                "Verified results\n已核对批次72639。\nErrors and side effects\n记录已写入。\n"
                "Pending user requests\n无\nCurrent work\n逐批核验。\nNext step\n继续核对。"
            )
        elif any(
            str(m.get("content")).startswith("# User Task\n# SubAgent Runner Task") for m in payload["messages"]
        ):
            kind = "子代理"
            self.child.set()
            text = "已独立核对，批次为72639。"
        elif self.background:
            kind = "后台"
        else:
            kind = "主对话"
            if not self.sent and self.turn in (2, 3, 4, 5, 16, 27):
                path = f"note-{self.label}.txt"
                action = {
                    2: ("write_file", {"path": path, "content": "合成批次 72639"}),
                    3: ("read_file", {"path": path}),
                    4: ("run_command", {"command": "printf cx72639"}),
                    5: (
                        "create_subagents",
                        {"items": [{"goal": "CX-CHILD 独立核对批次72639并回复编号。", "description": "复核批次"}]},
                    ),
                    16: ("read_file", {"path": path}),
                    27: ("run_command", {"command": "printf cx72639"}),
                }
                tool = (*action[self.turn], f"call_{self.label}_{self.turn}")
                self.sent = True
            elif self.turn >= 7:
                text += "".join(
                    f"样本{i:04d}号，逐项核对日期、货物、计划数量和签收数量，未见差异。\n" for i in range(135)
                )
        row = [n, self.label, self.turn, kind, payload["model"], len(data), len(names), tool and tool[0]]
        print(*row)
        with open("index.jsonl", "ab") as out:
            out.write(encode(row) + b"\n")
        return model_reply(payload, None if tool else text, tool)


def _wait_for_child_wake(scheduler, thread_id, timeout):
    # 成功通知先发布唤醒，再写关联观察，还要等调度器的合批窗口结束。
    deadline = time.monotonic() + timeout
    while True:
        events = scheduler.store.observations.unhandled_requiring_main(thread_id=thread_id)
        for event in events:
            if event.event_type == "subagent_runner_finished":
                wake = scheduler.store.wakes.pending_one(event.wake_signal_id)
                if (
                    wake is not None
                    and wake.reason == event.event_type
                    and thread_id in scheduler.ready_thread_ids()
                ):
                    return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"第六轮前等待 {timeout} 秒，线程 {thread_id} 的 subagent_runner_finished 仍未就绪。"
                f"请检查第五轮子代理终态、父级通知和调度队列，当前观察为 {[e.event_type for e in events]}"
            )
        time.sleep(min(0.2, remaining))


def replay(channel, sessions, turns, server, *, child_wake_timeout=None):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts import control_service
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.settings.model_profiles import (
        execute_model_profile_operation as profile,
    )
    from agent_py_agent.cli.workspace_resolution import owner_home_workspace_root
    from agent_py_agent.tests.test_session_task_real_chain import (
        AgentConfig,
        FakeDeliveryService,
        RealChain,
        SimpleAgent,
        _build_background_scheduler,
        _ready_gateway_paths,
    )

    user = "local-agent" if channel == "chat" else "ou_cxcache"
    owner = (
        {}
        if channel == "chat"
        else dict(my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=user)
    )

    class Chain(RealChain):
        def ask_via_worker(self, label, prompt):
            # 旧夹具只按 ok 选终态目录。新版 work_pending 也要由生产投影规则收尾。
            if Path.cwd().parent.name == REVISIONS[0]:
                return super().ask_via_worker(label, prompt)
            from agent_py_agent.agent.concurrency.interrupt import register_interruptible
            from agent_py_agent.agent.conversation.control_commands import (
                conversation_request_interrupt_name,
            )
            from agent_py_agent.agent.gateway_parts import request_execution, request_history
            from agent_py_agent.agent.gateway_parts.recovery import (
                gateway_terminal_projection_folder,
                terminalize_gateway_request_file,
            )

            progress, errors = {}, []
            request_history.repair_gateway_conversation_messages(
                self.agent.conversation_store,
                self.threads[label],
                errors,
                progress=progress,
            )
            if errors or not request_history.history_repair_ready(progress):
                raise RuntimeError(f"历史索引未就绪，请核对本线程历史 {progress} {errors}")
            from agent_py_agent.agent.common.json_io import write_json_file_atomic

            rid = f"rc-{label.lower()}-{next(self.asks)}"
            path = self.paths.processing / f"{rid}.json"
            write_json_file_atomic(
                path,
                dict(
                    id=rid,
                    kind="ask",
                    prompt=prompt,
                    status="processing",
                    turn_phase="open",
                    execution_attempt_id=f"rc-attempt-{rid}",
                    conversation=self._conversation(label),
                ),
            )
            with register_interruptible(conversation_request_interrupt_name(rid)):
                response = request_execution._handle_gateway_request(self.agent, path)
            terminalize_gateway_request_file(
                self.paths,
                path,
                gateway_terminal_projection_folder(self.paths, response),
                rid,
                conversation_store=self.agent.conversation_store,
                terminal_response=response,
            )
            return response

        def _conversation(self, label):
            return dict(
                canonical_user_id=user,
                channel=channel,
                channel_conversation_id="cx-" + label,
                channel_user_id=user,
            )

    base = f"http://127.0.0.1:{server.server_port}/v1"
    config = AgentConfig(
        model_backend="openai_compatible",
        api_base=base,
        model_name="cx-a",
        api_key="synthetic",
        stream_enabled=False,
        enable_tools=True,
        my_agent_home=os.environ["MY_AGENT_HOME"],
        gateway_workspace="gateway",
        memory_path="memory.jsonl",
        **owner,
    )

    # 旧版本机管理员的子代理用 CLI 子进程重新加载配置与工作目录。
    cfg = Path.cwd() / "synthetic.yaml"
    cfg.write_text(f'my_agent_home: "{config.my_agent_home}"\nstream_enabled: false\n', encoding="utf-8")
    config.config_path = str(cfg)
    agent = SimpleAgent(config, owner_home_workspace_root(config))
    ids = [str(UUID(int=i, version=4)) for i in (1, 2)]
    for pid, name in zip(ids, ("cx-a", "cx-b")):
        profile(
            agent,
            "add",
            {
                "profile_id": pid,
                "profile": {
                    "model_backend": "openai_compatible",
                    "api_base": base,
                    "api_key": "synthetic",
                    "model_name": name,
                    "model_context_window_tokens": 128000,
                },
            },
        )
    profile(agent, "set_default", {"profile_id": ids[0]})
    wire = server.wire
    chain = Chain(
        agent, _ready_gateway_paths(agent), wire, {}, _build_background_scheduler(agent, FakeDeliveryService())
    )
    for label in "ABC"[:sessions]:
        wire.child = threading.Event()
        wire.label = label
        tid = chain.open_session(label)
        print(channel, tid)
        for turn in range(1, turns + 1):
            wire.turn = turn
            wire.sent = False
            if turn == SWITCH:
                command = parse_conversation_control("/model " + ids[1])
                scope = control_service.GatewayControlScope(
                    user_id=user, channel=channel, conversation_id="cx-" + label
                )
                result = control_service.execute_gateway_conversation_control(agent, chain.paths, command, scope)
                if not result.ok:
                    raise RuntimeError(result.message)
            result = chain.ask(label, f"CX-{label}-{turn:02d} 请核对本批记录并给出结果。")
            if not result["ok"] and result.get("status") != "work_pending":
                raise RuntimeError(str(result)[:800])
            if turn == 5 and not wire.child.wait(90):
                raise RuntimeError("子代理未向本地模型发出请求，请检查 create_subagents 回执")
            if turn == 5 and child_wake_timeout is not None:
                _wait_for_child_wake(chain.scheduler, tid, child_wake_timeout)
                # 下一次前台请求也能接收完成事件，先让真实调度器单独处理这条唤醒。
                wire.background = True
                chain.drain()
                wire.background = False
            if turn == 6:
                wire.background = True
                now = time.time()
                job, *_ = agent.scheduler_repository.create_job(
                    SchedulerJobCreateRequest(
                        name="核对" + label,
                        prompt="CX-TIMER 确认本批记录已归档。",
                        thread_id=tid,
                        source_task_id="",
                        schedule={
                            "kind": "at",
                            "at": datetime.fromtimestamp(now - 1, UTC).isoformat(),
                            "timezone": "UTC",
                        },
                        misfire_grace_seconds=120,
                        skill_refs=[],
                        source_request_id="cx-timer-" + label,
                        now=now - 5,
                    )
                )
                chain.drain()
                rows, errors = agent.scheduler_repository.history(job_id=job["job_id"])
                if errors or not rows:
                    raise RuntimeError(f"定时任务无历史回执 {errors}")
                Path(f"timer-{label}.json").write_bytes(encode(rows))
                wire.background = False


def worker(args, *, child_wake_timeout=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.wire = Script()

        def guard(event, values):
            if event == "socket.connect" and values[1] != server.server_address:
                raise PermissionError("只允许连接回放 HTTP 端口")

        sys.addaudithook(guard)
        if server.server_port == 8420:
            raise RuntimeError("拒绝使用保留端口")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            scope = nullcontext
            if Path.cwd().parent.name != REVISIONS[0]:
                from agent_py_agent.agent.common.capacity_profile import gateway_hosted_scope

                scope = gateway_hosted_scope
            with scope():
                replay(args.worker, args.sessions, args.turns, server, child_wake_timeout=child_wake_timeout)
        finally:
            server.shutdown()
            thread.join()


# 字节近似与脚本模型 usage 同尺度。只在最长前缀选定后截整块。
BLOCK = 64 * 3


def lcp(a, b):
    lo, hi = 0, min(len(a), len(b)) + 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid
    return lo


class PrefixIndex:
    """按字典序插入，任一侧的最优前缀一定能在直接邻居取得。"""

    def __init__(self):
        self.keys = []
        self.latest = {}

    def match_and_add(self, seq, n):
        i = bisect_left(self.keys, seq)
        best = max(((lcp(seq, key), self.latest[key]) for key in self.keys[max(0, i - 1) : i + 1]), default=(0, 0))
        if seq not in self.latest:
            insort(self.keys, seq)
        self.latest[seq] = n
        return best


def locate(value, offset, path="$"):
    """返回紧凑 JSON 中首个不同字节的位置，数组追加的分隔符单列。"""
    if isinstance(value, dict):
        pos = 1
        for key, child in value.items():
            pos += len(encode(key)) + 1
            if offset < pos:
                return path + "." + key + "@key"
            size = len(encode(child))
            if offset < pos + size:
                return locate(child, offset - pos, path + "." + key)
            pos += size + 1
    if isinstance(value, list):
        pos = 1
        for i, child in enumerate(value):
            if offset == pos - 1:
                return f"{path}[{i}]@before"
            size = len(encode(child))
            if offset < pos + size:
                return locate(child, offset - pos, f"{path}[{i}]")
            pos += size + 1
    return f"{path}@{offset}"


def cause(row, body, previous, field):
    if row["kind"] == "探针":
        return "能力探针"
    if row["kind"] == "子代理":
        if previous and previous["kind"] == "子代理":
            return "子代理运行身份"
        return "子代理角色"
    if row["kind"] == "压缩" and not body.get("tools"):
        return "独立摘要请求"
    if not previous or previous["model"] != row["model"] or previous["kind"] == "探针":
        return "切换模型首调" if row["turn"] == SWITCH else "首次主请求"
    if field.endswith("@before") and field.startswith("$.messages["):
        return "历史末尾追加"
    if row["turn"] == SWITCH and previous["session"] != row["session"]:
        return "切换模型首调"
    if row["turn"] == 1 and row["session"] != previous["session"]:
        return "同用户新会话"
    # 工具目录可占用 system 后的独立消息。只调整断点标签，不改变计量字节。
    for i, message in enumerate(body["messages"][1:3], 1):
        if field.startswith(f"$.messages[{i}].content"):
            content = str(message.get("content"))
            if content.startswith("# Earlier Conversation Summary"):
                return "压缩后摘要"
            if row["kind"] == "后台" and previous["session"] != row["session"] and content.startswith("# User Task"):
                return "后台跨会话首条输入"
    if row["kind"] == "后台":
        if field.startswith("$.messages[0].content"):
            return "后台系统提示"
    return field.split("@")[0]


def losses(row):
    """首断点后缀互斥归账。拆开正常追加里的新内容、工具尾部和 64 token 对齐。"""
    facts = row["wire"]
    unpaid = facts["length"] - facts["prefix"]
    parts = {"块尾": row["unused"]}
    if row["cause"] == "历史末尾追加":
        parts["追加后的工具尾部"] = row["tail"]
        parts["追加消息"] = unpaid - row["tail"]
    else:
        parts[row["cause"]] = unpaid
    return parts


def measure(directory):
    rows = []
    indexes = {}
    bodies = []
    last_main = {}
    for line in (directory / "index.jsonl").read_bytes().splitlines():
        n, label, turn, kind, model, size, tools, action = json.loads(line)
        raw = (directory / f"raw/{n:04d}.json").read_bytes()
        body = json.loads(raw)
        if len(raw) != size or n != len(rows) + 1 or model != body["model"]:
            raise ValueError(f"请求索引不一致 {directory} {n}")
        row = dict(
            channel=directory.name,
            session=label,
            turn=turn,
            n=n,
            kind=kind,
            model=model,
            action=action,
            raw_bytes=size,
            tools=tools,
        )
        messages = body["messages"]
        if kind == "主对话":
            row["summary"] = any(
                str(m.get("content")).startswith("# Earlier Conversation Summary") for m in messages[1:3]
            )
            last = last_main.get(label)
            if last:
                prior_messages = last["messages"]
                row["retained"] = encode(prior_messages) == encode(messages[: len(prior_messages)])
                row["same_system"] = encode(messages[0]) == encode(prior_messages[0])
                row["same_tools"] = encode(body.get("tools")) == encode(last.get("tools"))
            last_main[label] = body
        system = messages[:1] if messages[0]["role"] == "system" else []
        front = {k: v for k, v in body.items() if k not in ("messages", "tools", "tool_choice")}
        front["system"] = system
        if tools:
            front.update(tools=body["tools"], tool_choice=body.get("tool_choice"))
        front["messages"] = messages[len(system) :]
        for mode, seq in (
            ("wire", encode(body)),
            ("front", encode(front)),
            ("history", encode({"model": model, "messages": messages})),
        ):
            owner_index = indexes.setdefault((mode, None), PrefixIndex())
            session_index = indexes.setdefault((mode, label), PrefixIndex())
            shared, best = owner_index.match_and_add(seq, n)
            local, own = session_index.match_and_add(seq, n)
            if local == shared and own:
                best = own
            hit = shared // BLOCK * BLOCK
            row[mode] = dict(
                length=len(seq),
                prefix=shared,
                hit=hit,
                best=best,
                local=local // BLOCK * BLOCK,
                rate=hit / len(seq),
            )
            if mode == "wire":
                prev = rows[best - 1] if best else None
                field = locate(body, shared) if best else "首次请求"
                row["field"] = field
                row["cause"] = cause(row, body, prev, field)
                row["old"] = bodies[best - 1][shared : shared + 36].decode(errors="replace") if best else ""
                row["new"] = seq[shared : shared + 36].decode(errors="replace")
                row["old_byte"] = bodies[best - 1][shared : shared + 1].hex() if best else ""
                row["new_byte"] = seq[shared : shared + 1].hex()
                marker = seq.rfind(b'],"tools":')
                row["tail"] = len(seq) - marker - 1 if marker >= 0 else 0
                row["unused"] = shared - hit
                row["receipts"] = [
                    m["tool_call_id"]
                    for m in messages
                    if m["role"] == "tool"
                    and m.get("tool_call_id") == f"call_{label}_{turn}"
                    and "status=succeeded;" in str(m["content"]).split("\n")[0]
                ]
                if kind == "后台":
                    reason = next(
                        (
                            m["content"]
                            for m in reversed(messages)
                            if str(m.get("content")).startswith(
                                "# Runtime Injection\n[background-main-agent-context]"
                            )
                        ),
                        "",
                    )
                    row["wake"] = reason.splitlines()[2] if reason else ""
                row["timer"] = row.get("wake") == "reason: scheduled_job_due"
                row["loss"] = losses(row)
                bodies.append(seq)
        rows.append(row)
    return rows


def summary(rows, mode):
    total = sum(r[mode]["length"] for r in rows)
    hit = sum(r[mode]["hit"] for r in rows)
    local = sum(r[mode]["local"] for r in rows)
    return dict(
        count=len(rows),
        length=total,
        hit=hit,
        rate=hit / total,
        local_rate=local / total,
        mean=sum(r[mode]["rate"] for r in rows) / len(rows),
    )


def verify(directory, rows, sessions, turns):
    for label in "ABC"[:sessions]:
        run = [r for r in rows if r["session"] == label]
        main = [r for r in run if r["kind"] == "主对话"]
        failures = []
        if {r["turn"] for r in main if not r["action"]} != set(range(1, turns + 1)):
            failures.append("主回合缺失")
        if any(r["model"] != ("cx-b" if r["turn"] >= SWITCH else "cx-a") for r in main):
            failures.append("模型切换与第15轮不一致")
        actions = {
            2: "write_file",
            3: "read_file",
            4: "run_command",
            5: "create_subagents",
            16: "read_file",
            27: "run_command",
        }
        for i, tool in actions.items():
            if not any(r["turn"] == i and r["action"] == tool for r in main):
                failures.append(f"第{i}轮缺少 {tool}")
            elif not any(r["turn"] == i and r["receipts"] for r in main):
                failures.append(f"第{i}轮缺少 {tool} 成功回执")
        if not any(r.get("summary") for r in main):
            failures.append("压缩后未见摘要回注")
        for kind in ("压缩", "后台", "子代理"):
            if not any(r["kind"] == kind for r in run):
                failures.append(f"缺少{kind}请求")
        timer = json.loads((directory / f"timer-{label}.json").read_bytes())
        if not any(r["timer"] for r in run) or timer[0]["status"] != "done":
            failures.append("定时唤醒未完成")
        if failures:
            raise ValueError(
                f"{directory}/{label} 回放不完整，查看 raw 与 index.jsonl 核对 " + "、".join(failures)
            )


def report(root, rev, channels, sessions, turns):
    rows = []
    for channel in channels:
        directory = root / rev / channel
        group = measure(directory)
        verify(directory, group, sessions, turns)
        rows.extend(group)
    path = root / rev
    with (path / "diff.jsonl").open("wb") as output:
        for row in rows:
            output.write(encode(row) + b"\n")
    results = {}
    for mode in ("wire", "front", "history"):
        groups = {"全部": summary(rows, mode)}
        for key in ("kind", "channel", "cause"):
            for value in sorted({r[key] for r in rows}):
                group = summary([r for r in rows if r[key] == value], mode)
                group["loss_pp"] = 100 * (group["length"] - group["hit"]) / groups["全部"]["length"]
                groups[key + "/" + value] = group
        results[mode] = groups
        for name, group in groups.items():
            if not name.startswith("cause/") or mode == "wire":
                print(rev, mode, name, group["count"], f"{group['rate']:.4%}", round(group.get("loss_pp", 0), 4))
    adjacent = [r for r in rows if "retained" in r]
    results["main_pairs"] = {
        "pairs": len(adjacent),
        **{key: sum(r[key] for r in adjacent) for key in ("retained", "same_system", "same_tools")},
    }
    total = results["wire"]["全部"]["length"]
    results["loss_pp"] = {
        cause: 100 * sum(row["loss"].get(cause, 0) for row in rows) / total
        for cause in sorted({key for row in rows for key in row["loss"]})
    }
    print(rev, "未命中百分点", results["loss_pp"])
    (path / "stats.json").write_bytes(encode(results))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--worker", choices=CHANNELS, help=argparse.SUPPRESS)
    p.add_argument("--root", type=Path, help="回放目录，默认创建全新临时目录")
    p.add_argument("--analyze", action="store_true", help="仅读取已捕获的请求并重新生成统计")
    p.add_argument("--sessions", type=int, default=3, help=argparse.SUPPRESS)
    p.add_argument("--turns", type=int, default=34)
    p.add_argument("--rev", help="九位 Git 提交号，默认依次测量两个基准版本")
    p.add_argument("--channel", choices=CHANNELS)
    args = p.parse_args()
    if args.rev is not None and not re.fullmatch("[0-9a-f]{9}", args.rev):
        p.error("--rev 请使用九位小写十六进制提交号")
    if args.sessions != 3 or args.turns < 30:
        p.error("每组需要 3 个会话，每个会话至少 30 轮")
    if args.worker:
        if (
            os.environ.get("MY_AGENT_HOME") != str(Path.cwd() / "agent")
            or os.environ.get("HOME") != str(Path.cwd() / "home")
            or os.environ.get("TMPDIR") != str(Path.cwd() / "tmp")
            or not (Path.cwd() / "raw").is_dir()
        ):
            p.error("worker 仅允许在回放隔离目录中运行")
        worker(args)
        return
    if args.analyze and not args.root:
        p.error("分析已有请求时请用 --root 指定回放目录")
    root = args.root.resolve() if args.root else Path(tempfile.mkdtemp(prefix="cxcache-")).resolve()
    print(root, flush=True)
    for rev in [args.rev] if args.rev else REVISIONS:
        channels = [args.channel] if args.channel else CHANNELS
        if not args.analyze:
            for channel in channels:
                run_version(root, rev, channel, args.sessions, args.turns)
        report(root, rev, channels, args.sessions, args.turns)


if __name__ == "__main__":
    main()
