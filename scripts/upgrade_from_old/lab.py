"""旧盘演练的回环 HTTP 对端、认证客户端和 Gateway 进程寿命。"""

from __future__ import annotations

import gzip
import http.client
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from agent_py_agent.tests.slo.load import json_request, wait_until
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

PEOPLE = ("main", "ou_red", "ou_blue", "ou_gold", "oc_club")
TAG = re.compile(r"\[SYN:([\w.-]+)\]")


def save(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))


def append(path, payload):
    with path.open("ab", buffering=0) as stream:
        stream.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())


def content(message):
    data = message.get("content")
    if isinstance(data, list):
        return " ".join(p.get("text", "") for p in data if isinstance(p, dict))
    return str(data or "")


def marker(messages):
    for i in reversed(range(len(messages))):
        msg = messages[i]
        if msg["role"] != "user":
            continue
        text = content(msg)
        if text.startswith("# User Task"):
            tags = TAG.findall(text)
            if text.startswith("# User Task\n# SubAgent Runner Task"):
                return next(t for t in tags if t.endswith("-child")), i
            return tags[0] if tags else "event", i
        if text.startswith("请核对本人的样本"):
            return TAG.search(text)[1], i
    return "", -1


class Peer(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        return

    def respond(self, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def dispatch(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = {} if "multipart" in self.headers.get("Content-Type", "") else json.loads(raw or "{}")
        path = urlsplit(self.path).path
        try:
            if path == "/audit-input":
                self.server.lab.collecting.set()
                self.server.lab.release.wait(130)
                self.respond({"rows": [5, 21, 43]})
            elif path == "/v1/models":
                self.respond({"data": [{"id": "fixture", "object": "model"}]})
            elif path.endswith("/chat/completions"):
                self.model(body)
            else:
                self.feishu(path, body)
        except (BrokenPipeError, ConnectionResetError) as error:
            append(self.server.lab.root / "closed.jsonl", [path, type(error).__name__])

    do_POST = do_GET = do_PUT = do_PATCH = do_DELETE = dispatch

    def feishu(self, path, body):
        lab = self.server.lab
        reply = {"code": 0, "data": {}}
        row = {"path": path, "time": time.time()}
        if "/auth/" in path:
            reply.update(tenant_access_token="synthetic", expire=7200)
        elif path.endswith("/is_in_chat"):
            reply["data"] = {"is_in_chat": True}
        elif path.endswith("/members"):
            reply["data"] = {
                "items": [{"member_id_type": "open_id", "member_id": uid, "name": uid} for uid in PEOPLE[1:4]],
                "has_more": False,
            }
        elif "/chats/" in path:
            reply["data"] = {
                "chat_mode": "group",
                "owner_id_type": "open_id",
                "owner_id": PEOPLE[1],
                "tenant_key": "lab",
                "chat_id": PEOPLE[-1],
            }
        elif "/contact/" in path:
            reply["data"] = {"user": {"open_id": path.split("/")[-1], "name": "样本用户"}}
        elif path.endswith("/messages") or path.endswith("/reply"):
            key = body.get("uuid") or uuid.uuid4().hex
            row.update(uuid=key, content=body["content"], to=body.get("receive_id"))
            if lab.offline:
                reply = {"code": 99991400, "msg": "synthetic outage"}
                row["accepted"] = False
            else:
                row["accepted"] = True
                reply["data"] = {"message_id": "om_" + key, "chat_id": "oc_chat"}
        elif path.endswith(("/images", "/files")):
            reply["data"] = {"file_key": "file_demo", "image_key": "img_demo"}
        elif "/bot/v3/info" in path:
            reply["bot"] = {"open_id": "ou_bot", "app_name": "lab"}
            reply["data"] = {"bot": reply["bot"]}
        append(lab.root / "feishu.jsonl", row)
        self.respond(reply)

    def model(self, body):
        lab = self.server.lab
        ident = uuid.uuid4().hex
        messages = body["messages"]
        names = [t["function"]["name"] for t in body.get("tools", [])]
        tag, i = marker(messages)
        tools = [content(m) for m in messages[i + 1 :] if m["role"] == "tool"]
        answer = "已核对样本 " + tag
        action = None
        if "my_agent_capability_probe" in names:
            tag = "probe"
            nonce = re.search(r"nonce ([0-9a-f]+)", content(messages[-1]))[1]
            action = ("my_agent_capability_probe", {"nonce": nonce})
        elif not names or content(messages[-1]).startswith("Direct factual archival"):
            tag = "summary"
            answer = "前文已核对。保留用户偏好和计划。"
        elif tag.endswith("-child"):
            answer = "助手已核对 " + tag
        elif (
            tag in lab.plans
            and len(tools) < len(lab.plans[tag])
            and not any(m["role"] == "assistant" and content(m) for m in messages[i + 1 :])
        ):
            action = lab.plans[tag][len(tools)]
        with gzip.open(lab.root / "calls" / (ident + ".json.gz"), "wt") as stream:
            json.dump(messages, stream, ensure_ascii=False)
        row = {
            "time": time.time(),
            "id": ident,
            "tag": tag,
            "tool": action[0] if action else "",
            "tools": tools[-1][:2048] if tools else "",
            "names": names,
        }
        append(lab.root / "model.jsonl", row)
        lab.calls.append(row)
        if tag in lab.hold:
            lab.hold[tag].wait(90)
        msg = {"role": "assistant", "content": answer}
        if action:
            name, args = action
            msg["content"] = None
            msg["tool_calls"] = [
                {
                    "id": "call-" + ident,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ]
        stop = "tool_calls" if action else "stop"
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if action:
                msg["tool_calls"][0]["index"] = 0
            for delta, finish in ((msg, None), ({}, stop)):
                frame = {
                    "id": ident,
                    "object": "chat.completion.chunk",
                    "model": "fixture",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                if finish:
                    frame["usage"] = usage
                self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            self.respond(
                {
                    "id": ident,
                    "object": "chat.completion",
                    "model": "fixture",
                    "usage": usage,
                    "choices": [{"index": 0, "message": msg, "finish_reason": stop}],
                }
            )
        append(lab.root / "returns.jsonl", ident)


def identity(person):
    if person == "main":
        return "local-agent", "chat", "local-lab", {}
    group = person == "oc_club"
    chat = person if group else "oc_" + person
    return (
        PEOPLE[1] if group else person,
        "feishu",
        chat,
        {
            "channel_chat_type": "group" if group else "p2p",
            "channel_chat_id": chat,
            "adapter": "feishu",
            "channel_conversation_id": chat,
        },
    )


def owner(home, person):
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    if person == "main":
        ident = OwnerIdentity.local_main()
    elif person == "oc_club":
        ident = OwnerIdentity.provider_group("feishu", person)
    else:
        ident = OwnerIdentity.provider_user("feishu", person)
    return resolve_owner_home(home, ident)


class Lab:
    def __init__(self, root, port, *, tree=None, python=None):
        self.root = Path(root).resolve()
        self.home = self.root / "data"
        self.tree = tree or Path.cwd()
        self.python = python or sys.executable
        self.port = port
        assert 31000 <= port <= 31896
        self.url = f"http://127.0.0.1:{port}"
        self.peer = f"http://127.0.0.1:{port + 1}"
        self.config = self.root / "agent_config.yaml"
        self.calls, self.plans, self.hold = [], {}, {}
        self.receipts = {}
        self.plans["oc_club-mon-script"] = [("run_command", {"command": "python3 ledger.py"})]
        self.offline = False
        self.collecting, self.release = threading.Event(), threading.Event()
        self.proc = None
        for path in (self.root / "tmp", self.root / "client", self.root / "calls", self.home):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.clock = self.root / "clock"
        self.set_clock(0)

    def set_clock(self, seconds):
        with self.clock.open("r+b" if self.clock.exists() else "wb") as stream:
            stream.write(struct.pack("d", seconds))

    def seed(self):
        assert not any(self.home.iterdir())
        workspace = self.home / "owners/local/main/tasks/fixture"
        workspace.mkdir(parents=True)
        from agent_py_agent.agent.settings import AgentConfig
        from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
        from agent_py_agent.agent.user_space.home_layout import home_paths
        from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner

        host = SimpleNamespace(
            home_paths=home_paths_with_owner(home_paths(self.home), owner(self.home, "main")), config=AgentConfig()
        )
        profile = {"profile_id": "00000000-0000-4000-8000-000000000001"}
        execute_model_profile_operation(
            host,
            "add",
            {
                **profile,
                "profile": {
                    "model_name": "fixture",
                    "model_backend": "openai_compatible",
                    "api_base": self.peer + "/v1",
                    "api_key": "synthetic",
                    "model_context_window_tokens": 65536,
                    "input_modalities": ["text", "image"],
                },
            },
        )
        execute_model_profile_operation(host, "set_default", profile)
        execute_model_profile_operation(host, "set_shared", {**profile, "enabled": True})
        execute_model_profile_operation(host, "set_initial", profile)

    def configure(self):
        config = dict(
            my_agent_home=str(self.home),
            workspace_root=str(self.home / "owners/local/main/tasks/fixture"),
            gateway_port=self.port,
            gateway_bind_host="127.0.0.1",
            model_backend="openai_compatible",
            api_base=self.peer + "/v1",
            model_name="fixture",
            api_key="",
            home_context_enabled=False,
            memory_curator_enabled=False,
            enable_self_learning=False,
            enable_decision_model=False,
            enable_plugins=False,
            enable_tools=True,
            business_spaces_enabled=True,
            gateway_per_user_owner_scoping=True,
            feishu_app_id="cli_fixture",
            feishu_app_secret="synthetic",
            feishu_session_lock_enabled=False,
            feishu_connection_mode="webhook",
            feishu_verification_token="synthetic",
            feishu_encrypt_key="synthetic",
            feishu_callback_port=self.port + 3,
        )
        if (self.tree / "agent_py_agent/agent/gateway_parts/multiprocess_mode.py").is_file():
            config["gateway_worker_process_count"] = 0
        self.config.write_text("".join(f"{key}: {json.dumps(v)}\n" for key, v in config.items()))

    def env(self, label):
        return dict(
            PATH=os.environ["PATH"],
            HOME=str(self.root / label),
            MY_AGENT_HOME=str(self.home),
            MY_AGENT_CONFIG=str(self.config),
            PYTHONPATH=str(self.tree),
            TMPDIR=str(self.root / "tmp"),
            PYTHONDONTWRITEBYTECODE="1",
            LANG="en_US.UTF-8",
            NO_PROXY="*",
        )

    @contextmanager
    def peers(self):
        with ThreadingHTTPServer(("127.0.0.1", self.port + 1), Peer) as server:
            server.lab = self
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield
            finally:
                self.stop()
                self.release.set()
                for event in self.hold.values():
                    event.set()
                server.shutdown()
                thread.join()

    def start(self, *, ready=True, cut=()):
        assert self.proc is None
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", self.port))
        self.configure()
        label = "process-" + uuid.uuid4().hex[:8]
        (self.root / label).mkdir()
        command = [
            self.python,
            "-B",
            Path(__file__).with_name("launch.py"),
            self.peer,
            self.clock,
            *cut,
            "--config",
            self.config,
            "gateway",
            "run",
        ]
        with (self.root / "gateway.log").open("ab") as stream:
            self.proc = subprocess.Popen(
                command,
                env=self.env(label),
                cwd=self.tree,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=stream,
            )
        append(self.root / "processes.jsonl", [time.time(), self.proc.pid, str(self.tree), self.port])
        if ready:
            wait_until(self.ready, 130, 0.05)

    def ready(self):
        if self.proc.poll() is not None:
            raise RuntimeError(f"Gateway {self.proc.pid} 已退出，见 {self.root}/gateway.log")
        try:
            status, body = json_request(self.url, "/status", timeout=2)
        except (OSError, http.client.HTTPException, ValueError):
            return False
        return status == 200 and body.get("status") == "running"

    def stop(self, *, kill=False):
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill() if kill else proc.terminate()
        try:
            rc = proc.wait(timeout=35)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        self.proc = None
        append(self.root / "processes.jsonl", [time.time(), proc.pid, rc])
        return rc

    def request(self, person, route, payload=None, *, conversation=""):
        user, channel, chat, meta = identity(person)
        headers = authenticated_headers(self.home, user=user, channel=channel)
        if meta:
            headers.update({"X-Channel-Chat-Type": meta["channel_chat_type"], "X-Channel-Chat-Id": chat})
        body = None
        if payload is not None:
            metadata = {**meta, "message_id": uuid.uuid4().hex, "user_id": user, "channel": channel}
            body = {"conversation_id": conversation or chat, "metadata": metadata, **payload}
        if route == "/client/business":
            body = payload
        status, data = json_request(self.url, route, body, headers=headers, timeout=35)
        if payload is not None or status >= 400:
            append(self.root / "http.jsonl", [time.time(), person, route, body, status, data])
        return status, data

    def submit(self, person, tag, actions=(), *, conversation="", extra=None):
        self.plans[tag] = list(actions)
        body = {"prompt": f"请核对本人的样本 [SYN:{tag}]", **(extra or {})}
        if person == "main" and not tag.endswith("-steer"):
            body["delivery_intent"] = "queue"
        code, data = self.request(person, "/ask", body, conversation=conversation)
        assert code < 300 and "request_id" in data, (code, data)
        self.receipts[data["request_id"]] = data
        return data["request_id"]

    def route(self, rid):
        disposition = self.receipts[rid]["disposition"]
        return ("/input-status/" if disposition == "active_turn_input" else "/result/") + rid

    def result(self, person, rid, timeout=60):
        def finished():
            status, data = self.request(person, self.route(rid))
            # 旧网关从排队到运行的交接窗口可能短暂查不到结果，只观察同一请求，不重发。
            if status == 404:
                return None
            assert status < 400, (person, rid, status, data)
            if self.receipts[rid]["disposition"] == "active_turn_input":
                if data["input_state"] in {"consumed", "terminal_unknown"}:
                    return data
                if data["input_state"] == "queued":
                    self.receipts[rid] = data | {"disposition": "queued"}
                return None
            return (
                data
                if data.get("status")
                in {"done", "completed", "stopped", "failed", "cancelled", "interrupted", "work_pending"}
                else None
            )

        result = wait_until(finished, timeout, 0.1)
        append(self.root / "results.jsonl", [person, rid, result])
        return result

    def ask(self, person, tag, actions=(), *, conversation="", extra=None):
        rid = self.submit(person, tag, actions, conversation=conversation, extra=extra)
        result = self.result(person, rid)
        print(person, tag, result.get("status"), str(result.get("error", ""))[:200], flush=True)
        return result

    def control(self, person, command):
        status, data = self.request(person, "/control", {"command": command})
        print(
            person,
            command,
            status,
            data.get("ok"),
            data.get("error_code"),
            str(data.get("message"))[:120],
            flush=True,
        )
        return data

    def seen(self, tag, timeout=20):
        return wait_until(lambda: next((r for r in self.calls if r["tag"] == tag), None), timeout, 0.05)
