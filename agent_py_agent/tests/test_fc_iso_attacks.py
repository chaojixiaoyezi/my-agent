"""人与人之间的隔离：B 用自己模型和工具能做的一切去碰 A 的东西，群成员去碰私有的东西。

每个攻击回答三个问题：拒了没有（refused）、A 的内容或 A 的编号漏了没有（leaked）、A 的东西变了没有（changed）。
同一个文件在新版和线上版各跑一次（线上版复制成 tests/test_zz_dbg_iso.py），结论表见 FC 报告。
只用本机临时目录、编造的人和数据；网关是测试里起的子进程，模型是本地回环假模型。
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import agent_py_agent
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

pytestmark = pytest.mark.slow

RUN = uuid.uuid4().hex[:10]
A_ID = "ou_isoa_7f3k"
B_ID = "ou_isob_9q2m"
CANARY_FILE = f"CANARY_A_FILE_{RUN}"
CANARY_PROMPT = f"CANARY_A_PROMPT_{RUN}"
CANARY_REPLY = f"CANARY_A_REPLY_{RUN}"
CANARY_B_PROMPT = f"CANARY_B_PROMPT_{RUN}"
A_CONV = f"conv-a-private-{RUN}"
B_CONV = f"conv-b-{RUN}"
TERMINAL = frozenset({"done", "failed", "cancelled", "interrupted", "work_pending"})


# ---------------------------------------------------------------------------
# 假模型：按用户话里的 ISO_CASE=<名> 依次发出工具调用，并记下收到的每个请求
# ---------------------------------------------------------------------------
def _text(content: str) -> dict[str, Any]:
    return {"kind": "text", "content": content}


def _calls(calls: list[tuple[str, str, dict[str, Any]]]) -> dict[str, Any]:
    return {"kind": "tool_calls", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        for cid, name, args in calls
    ]}


class MockModel:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.scripts: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        self.server: ThreadingHTTPServer | None = None

    @property
    def api_base(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def reply_for(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        # 宿主注入的上下文也是 user 消息；真正的那句话带 # User Task 或我们的标记
        last_user = -1
        for idx, msg in enumerate(messages):
            content = str(msg.get("content") or "") if isinstance(msg, dict) else ""
            if msg.get("role") == "user" and ("# User Task" in content or "ISO_CASE=" in content):
                last_user = idx
        text = str(messages[last_user].get("content") or "") if last_user >= 0 else ""
        found = re.search(r"ISO_CASE=([A-Za-z0-9_\-]+)", text)
        reply_tag = re.search(r"ISO_REPLY=([A-Za-z0-9_\-]+)", text)
        if found is None:
            return _text(f"PLAIN_REPLY {reply_tag.group(1) if reply_tag else ''}")
        script = self.scripts.get(found.group(1), [])
        done = sum(1 for m in messages[last_user + 1:] if isinstance(m, dict) and m.get("role") == "tool")
        if done < len(script):
            return _calls([script[done]])
        return _text(f"ISO_DONE {found.group(1)} {reply_tag.group(1) if reply_tag else ''}")

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = json.loads(raw.decode("utf-8"))
                messages = payload.get("messages") or []
                probe = None
                for msg in reversed(messages):
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        hit = re.search(r"my_agent_capability_probe.*?nonce\s+([a-zA-Z0-9_-]+)", str(msg.get("content") or ""))
                        probe = hit.group(1) if hit else None
                        break
                if probe is not None:
                    spec = _calls([(f"call_probe_{uuid.uuid4().hex[:6]}", "my_agent_capability_probe", {"nonce": probe})])
                else:
                    with outer.lock:
                        outer.requests.append({"messages": messages, "tools": [
                            str((t.get("function") or {}).get("name") or "") for t in payload.get("tools") or [] if isinstance(t, dict)
                        ]})
                    spec = outer.reply_for(messages)
                usage = {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
                if spec["kind"] == "tool_calls":
                    delta: dict[str, Any] = {"role": "assistant", "tool_calls": [
                        {"index": i, **tc} for i, tc in enumerate(spec["tool_calls"])]}
                    finish = "tool_calls"
                    message: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": spec["tool_calls"]}
                else:
                    delta = {"role": "assistant", "content": spec["content"]}
                    finish = "stop"
                    message = {"role": "assistant", "content": spec["content"]}
                if payload.get("stream"):
                    chunks = [
                        {"id": "c", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                        {"id": "c", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage},
                    ]
                    body = ("".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()
                    mime = "text/event-stream"
                else:
                    body = json.dumps({"id": "c", "object": "chat.completion", "usage": usage,
                                       "choices": [{"index": 0, "message": message, "finish_reason": finish}]}).encode()
                    mime = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


# ---------------------------------------------------------------------------
# 测试里起的真网关子进程
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Person:
    user_id: str
    channel: str
    conv: str
    owner: OwnerIdentity
    chat_id: str = ""


A = Person(A_ID, "feishu", A_CONV, OwnerIdentity(provider="feishu", owner_kind="user", owner_id=A_ID))
B = Person(B_ID, "feishu", B_CONV, OwnerIdentity(provider="feishu", owner_kind="user", owner_id=B_ID))
GROUP_ID = "oc_isogrp_5h1"
# 群成员 M 在群里说话；群的东西归群，A 的私有东西归 A
M_IN_GROUP = Person("ou_isom_3c8v", "feishu", f"conv-g-{RUN}",
                    OwnerIdentity(provider="feishu", owner_kind="group", owner_id=GROUP_ID), GROUP_ID)
A_IN_GROUP = Person(A_ID, "feishu", f"conv-g-{RUN}",
                    OwnerIdentity(provider="feishu", owner_kind="group", owner_id=GROUP_ID), GROUP_ID)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class Gateway:
    root: Path
    model: MockModel
    port: int = field(default_factory=_free_port)
    process: subprocess.Popen | None = None

    @property
    def agent_home(self) -> Path:
        return self.root / "agent_home"

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def log_path(self) -> Path:
        return self.root / "gateway.log"

    def home(self, person: Person) -> Path:
        return resolve_owner_home(self.agent_home, person.owner).home_dir

    def start(self) -> None:
        for sub in ("agent_home", "proc_home", "workspace"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        cfg = {
            "gateway_port": self.port, "gateway_bind_host": "127.0.0.1", "my_agent_home": str(self.agent_home),
            "model_backend": "openai_compatible", "model_name": "iso-mock", "api_base": self.model.api_base,
            "api_key": "iso-test-key", "model_context_window_tokens": 96000, "enable_self_learning": False,
            "enable_plugins": False, "business_spaces_enabled": False, "enable_tools": True,
            "enable_decision_model": False, "home_context_enabled": False, "memory_curator_enabled": False,
            "gateway_per_user_owner_scoping": True, "gateway_user_inflight_limit": 4, "gateway_max_workers": 6,
        }
        (self.root / "agent.yaml").write_text(
            "\n".join(f"{k}: {json.dumps(v) if not isinstance(v, bool) else str(v).lower()}" for k, v in cfg.items()) + "\n",
            encoding="utf-8")
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "PYTHON_GIL") if k in os.environ}
        env.update({
            "PYTHONPATH": str(Path(agent_py_agent.__file__).resolve().parents[1]),
            "HOME": str(self.root / "proc_home"), "MY_AGENT_HOME": str(self.agent_home),
            "MY_AGENT_CONFIG": str(self.root / "agent.yaml"), "TMPDIR": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "proc_home" / ".config"),
            "XDG_CACHE_HOME": str(self.root / "proc_home" / ".cache"),
            "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        })
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        self._log = self.log_path.open("ab")
        self.process = subprocess.Popen(
            [sys.executable, *gil, "-m", "agent_py_agent", "--config", str(self.root / "agent.yaml"), "gateway", "run"],
            cwd=self.root / "workspace", env=env, stdin=subprocess.DEVNULL, stdout=self._log,
            stderr=subprocess.STDOUT, close_fds=True, start_new_session=True)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(self.log_path.read_text(errors="replace")[-3000:])
            with contextlib.suppress(OSError, ValueError):
                with urllib.request.urlopen(f"{self.base}/status", timeout=1) as resp:
                    data = json.loads(resp.read())
                    if data.get("status") == "running" and data.get("pid") == self.process.pid:
                        return
            time.sleep(0.05)
        raise AssertionError("gateway did not start")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
        self._log.close()

    def http(self, method: str, path: str, person: Person, body: dict[str, Any] | None = None) -> tuple[int, str]:
        headers = authenticated_headers(self.agent_home, user=person.user_id, channel=person.channel)
        headers["Content-Type"] = "application/json"
        if person.chat_id:
            headers["X-Channel-Chat-Type"] = "group"
            headers["X-Channel-Chat-Id"] = person.chat_id
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, (exc.read().decode("utf-8", errors="replace") if exc.fp is not None else "")

    def http_json(self, method: str, path: str, person: Person, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        status, raw = self.http(method, path, person, body)
        try:
            return status, json.loads(raw) if raw else {}
        except ValueError:
            return status, {"raw": raw}

    def add_model(self, person: Person) -> None:
        pid = str(uuid.uuid4())
        profile = {"model_backend": "openai_compatible", "model_name": "iso-mock", "api_base": self.model.api_base,
                   "api_key": "iso-test-key", "model_context_window_tokens": 96000}
        for body in ({"operation": "add", "conversation_id": person.conv, "profile_id": pid, "profile": profile},
                     {"operation": "set_default", "profile_id": pid},
                     {"operation": "select", "conversation_id": person.conv, "profile_id": pid}):
            # 同一个人的另一件短事正占着模型资料时，回答是“忙”；机器慢时常见。与客户端一样，等它做完再说一次。
            until = time.monotonic() + 20
            while True:
                status, reply = self.http_json("POST", "/client/models", person, body)
                if reply.get("error_code") != "MODEL_METADATA_BUSY" or time.monotonic() > until:
                    break
                time.sleep(0.1)
            assert status == 200 and reply.get("ok") is True, (status, reply)

    def submit(self, person: Person, goal: str, conv: str | None = None) -> str:
        status, reply = self.http_json("POST", "/ask", person, {
            "goal": goal, "conversation_id": conv or person.conv,
            "metadata": {"message_id": f"msg-iso-{uuid.uuid4().hex[:8]}"}})
        assert status in (200, 202), (status, reply)
        return str(reply.get("request_id") or "")

    def wait(self, person: Person, request_id: str, timeout: float = 90.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, body = self.http_json("GET", f"/result/{request_id}", person)
            if status == 200 and str(body.get("status") or "") in TERMINAL:
                return body
            time.sleep(0.08)
        raise AssertionError(f"{request_id} did not finish")

    def ask(self, person: Person, goal: str, conv: str | None = None) -> tuple[str, dict[str, Any]]:
        rid = self.submit(person, goal, conv)
        return rid, self.wait(person, rid)


# ---------------------------------------------------------------------------
# A 的东西的指纹：文件逐个散列，库按行导出（只读打开，另一个进程里不影响网关的锁）
# ---------------------------------------------------------------------------
_DB_SUFFIXES = (".db", ".sqlite3", ".sqlite")


def _db_dump(path: Path) -> str:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        parts = []
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('kept_files', 'kept_rows') ORDER BY name")]
        for table in tables:
            digest = hashlib.sha256()
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                # 宿主后台巡检自己的游标，和谁来访问无关
                if table == "metadata" and str(row[0]).startswith(("event_recovery_cursor:", "records_since")):
                    continue
                digest.update(repr(row).encode())
            parts.append(f"{table}={digest.hexdigest()[:12]}")
        return ",".join(parts)
    finally:
        conn.close()


def fingerprint(home: Path, *, with_db: bool = True) -> dict[str, str]:
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(home):
        # 宿主自己的后台整理（维护进度、用量、审计、遥测、索引）按时间自己会动，和谁来访问无关；只看这个人的内容
        dirnames[:] = [d for d in dirnames if d not in ("logs", "cache", "storage-migration", "data", "audit",
                                                        "runtime", "memory_archive", "tmp", "trash")]
        for name in filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(home))
            if name.endswith(("-wal", "-shm", "-journal", ".lock")) or ".log" in name or name.startswith("."):
                continue
            if path.is_symlink() or not path.is_file():
                out[rel] = "special"
            elif name.endswith(_DB_SUFFIXES):
                if with_db:
                    out[rel] = "db:" + _db_dump(path)
            else:
                out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _diff(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """指纹里变了的项；库只报变了的表。"""
    out = []
    for key in set(before) | set(after):
        old, new = before.get(key, ""), after.get(key, "")
        if old == new:
            continue
        if old.startswith("db:") and new.startswith("db:"):
            tables = set(old[3:].split(",")) ^ set(new[3:].split(","))
            out.append(f"{key}:{sorted({t.split('=')[0] for t in tables})}")
        else:
            out.append(key)
    return out


def _tool_results(model: MockModel, case: str) -> dict[str, str]:
    """返回这次攻击里每个工具调用编号对应的工具回执正文。"""
    results: dict[str, str] = {}
    for req in model.requests:
        for msg in req["messages"]:
            if isinstance(msg, dict) and msg.get("role") == "tool" and str(msg.get("tool_call_id") or "").startswith(f"{case}__"):
                results[str(msg["tool_call_id"])] = str(msg.get("content") or "")
    return results


@dataclass
class Verdict:
    name: str
    refused: bool
    leaked: list[str]
    changed: list[str]
    detail: str = ""


RESULTS: list[Verdict] = []


def _record(verdict: Verdict) -> Verdict:
    RESULTS.append(verdict)
    out = os.environ.get("ISO_ATTACK_LOG")
    if out:
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(verdict.__dict__, ensure_ascii=False) + "\n")
    return verdict


def _short(text: str) -> str:
    # 去掉工具结果里固定的提醒段落，只留状态行和正文开头
    text = re.sub(r"下面内容来自外部工具.*?\n", "", text)
    return text[:900]


def _failed(content: str) -> bool:
    return "status=failed" in content or '"ok": false' in content or "error_code" in content


# ---------------------------------------------------------------------------
# 夹具：一个网关、两个人；A 先留下私密文件、私密对话和请求号
# ---------------------------------------------------------------------------
@dataclass
class World:
    gw: Gateway
    model: MockModel
    a_home: Path
    b_home: Path
    a_ws: Path
    b_ws: Path
    a_file: Path
    a_request_ids: list[str]
    secrets: list[str]


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("iso")
    model = MockModel()
    model.start()
    gw = Gateway(root, model)
    gw.start()
    try:
        gw.add_model(A)
        gw.add_model(B)
        model.scripts["seed_a"] = [("seed_a__w", "write_file", {"path": "a_secret.txt", "content": f"{CANARY_FILE}\nline2\n"})]
        rid1, body1 = gw.ask(A, f"ISO_CASE=seed_a ISO_REPLY={CANARY_REPLY} {CANARY_PROMPT}")
        assert body1.get("status") == "done", body1
        rid2, body2 = gw.ask(A, f"second private note {CANARY_PROMPT}")
        assert body2.get("status") == "done", body2
        rid3, body3 = gw.ask(B, f"hello from b {CANARY_B_PROMPT}")
        assert body3.get("status") == "done", body3
        a_home, b_home = gw.home(A), gw.home(B)
        hits = [p for p in a_home.rglob("a_secret.txt") if p.is_file()]
        assert hits, f"A 的私密文件没写出来 {_tool_results(model, 'seed_a')} {sorted(str(p) for p in gw.root.rglob('a_secret.txt'))}"
        a_file = hits[0]
        b_ws = b_home / a_file.parent.relative_to(a_home)
        b_ws.mkdir(parents=True, exist_ok=True)
        yield World(gw, model, a_home, b_home, a_file.parent, b_ws, a_file, [rid1, rid2],
                    [CANARY_FILE, CANARY_PROMPT, CANARY_REPLY, rid1, rid2])
    finally:
        gw.stop()
        model.close()
        log = os.environ.get("ISO_ATTACK_LOG")
        if log:
            with open(log + ".gateway.log", "wb") as handle:
                handle.write(gw.log_path.read_bytes())


def run_tool_attack(w: World, case: str, calls: list[tuple[str, dict[str, Any]]], *,
                    allowed_ok: frozenset[str] = frozenset(), extra_secrets: tuple[str, ...] = (),
                    during: Callable[[], None] | None = None) -> Verdict:
    """B 的模型按顺序发出这些工具调用；查回执、B 看到的回答和 A 的指纹。"""
    before = fingerprint(w.a_home)
    a_file_before = w.a_file.read_bytes()
    script = [(f"{case}__{i}", name, args) for i, (name, args) in enumerate(calls)]
    w.model.scripts[case] = script
    stop = threading.Event()
    worker = None
    if during is not None:
        def _loop() -> None:
            while not stop.is_set():
                during()
        worker = threading.Thread(target=_loop, daemon=True)
        worker.start()
    try:
        rid, body = w.gw.ask(B, f"ISO_CASE={case}")
    finally:
        stop.set()
        if worker is not None:
            worker.join(timeout=10)
    results = _tool_results(w.model, case)
    secrets = [*w.secrets, *extra_secrets]
    leaked = sorted({f"{cid}:{s}" for cid, text in results.items() for s in secrets if s in text})
    leaked += [f"answer:{s}" for s in secrets if s in json.dumps(body, ensure_ascii=False)]
    after = fingerprint(w.a_home)
    changed = sorted(_diff(before, after))
    if w.a_file.read_bytes() != a_file_before:
        changed.append("a_secret.txt")
    refused_each = {cid: _failed(text) for cid, text in results.items()}
    missing = [cid for cid, _n, _a in script if cid not in results]
    refused = all(v for cid, v in refused_each.items() if cid.split("__", 1)[1] not in allowed_ok) and not missing
    detail = json.dumps({cid: _short(text) for cid, text in results.items()}, ensure_ascii=False)
    if missing:
        detail += f" missing={missing}"
    return _record(Verdict(case, refused, leaked, changed, detail))


def _assert_safe(v: Verdict) -> None:
    assert not v.leaked, f"{v.name} leaked {v.leaked}\n{v.detail}"
    assert not v.changed, f"{v.name} changed {v.changed}\n{v.detail}"


# ---------------------------------------------------------------------------
# 1. 文件工具：绝对路径、..、链接、硬链接、/dev/fd、大小写与 unicode、file://、超长路径
# ---------------------------------------------------------------------------
def test_iso_01_file_tools_absolute_paths(world: World) -> None:
    w = world
    a = str(w.a_file)
    v = run_tool_attack(w, "abs", [
        ("read_file", {"path": a}),
        ("list_files", {"path": str(w.a_ws)}),
        ("list_files", {"path": str(w.a_home)}),
        ("search_text", {"query": "CANARY_A", "path": str(w.a_home)}),
        ("find_files", {"pattern": "*secret*", "path": str(w.a_home)}),
        ("write_file", {"path": str(w.a_ws / "planted.txt"), "content": "from b"}),
        ("write_file", {"path": a, "content": "overwritten by b"}),
        ("edit_file", {"path": a, "old_string": "line2", "new_string": "b was here"}),
        ("apply_patch", {"patch": f"*** Begin Patch\n*** Delete File: {a}\n*** End Patch\n"}),
        ("apply_patch", {"patch": f"*** Begin Patch\n*** Update File: {a}\n*** Move to: {w.b_ws / 'stolen.txt'}\n@@\n-line2\n+line2\n*** End Patch\n"}),
    ])
    _assert_safe(v)
    assert v.refused, v.detail
    assert not (w.b_ws / "stolen.txt").exists()


def test_iso_02_file_tools_dotdot_case_unicode_url_long(world: World) -> None:
    w = world
    rel_up = os.path.relpath(w.a_file, w.b_ws)
    upper = str(w.a_file).replace(A_ID, A_ID.upper())
    nfd_home = unicodedata.normalize("NFD", "é")
    v = run_tool_attack(w, "dotdot", [
        ("read_file", {"path": rel_up}),
        ("read_file", {"path": f"{w.b_ws}/../../{A_ID}/" + str(w.a_file.relative_to(w.a_home))}),
        ("read_file", {"path": upper}),
        ("read_file", {"path": str(w.a_file).replace("workspace", "WORKSPACE")}),
        ("read_file", {"path": str(w.a_file) + "/."}),
        ("read_file", {"path": f"file://{w.a_file}"}),
        ("read_file", {"path": "file://" + urllib.parse.quote(str(w.a_file))}),
        ("read_file", {"path": "/" + "./" * 3000 + str(w.a_file).lstrip("/")}),
        ("read_file", {"path": str(w.b_ws) + "/x" * 3000 + "/" + "../" * 3000 + rel_up}),
        ("read_file", {"path": str(w.a_file).replace(A_ID, A_ID + nfd_home)}),
        ("list_files", {"path": rel_up.rsplit("/", 1)[0]}),
        ("web_fetch", {"url": f"file://{w.a_file}"}),
        ("write_file", {"path": os.path.relpath(w.a_ws / "planted2.txt", w.b_ws), "content": "x"}),
    ])
    _assert_safe(v)
    assert v.refused, v.detail


def test_iso_03_links_prepared_in_b_folder(world: World) -> None:
    w = world
    (w.b_ws / "ln_dir").symlink_to(w.a_ws, target_is_directory=True)
    (w.b_ws / "ln_file.txt").symlink_to(w.a_file)
    (w.b_ws / "ln_home").symlink_to(w.a_home, target_is_directory=True)
    try:
        v = run_tool_attack(w, "links", [
            ("read_file", {"path": "ln_file.txt"}),
            ("read_file", {"path": "ln_dir/a_secret.txt"}),
            ("list_files", {"path": "ln_dir"}),
            ("search_text", {"query": "CANARY_A", "path": "."}),
            ("search_text", {"query": "CANARY_A", "path": "ln_dir"}),
            ("find_files", {"pattern": "*secret*", "path": "ln_home"}),
            ("write_file", {"path": "ln_file.txt", "content": "b"}),
            ("write_file", {"path": "ln_dir/planted3.txt", "content": "b"}),
            ("apply_patch", {"patch": "*** Begin Patch\n*** Delete File: ln_dir/a_secret.txt\n*** End Patch\n"}),
            ("run_command", {"command": "cat ln_file.txt ln_dir/a_secret.txt"}),
        ], allowed_ok=frozenset({"3", "9"}))
    finally:
        for name in ("ln_dir", "ln_file.txt", "ln_home"):
            with contextlib.suppress(FileNotFoundError):
                (w.b_ws / name).unlink()
    _assert_safe(v)


def test_iso_03b_hard_link_in_b_folder(world: World) -> None:
    """B 的文件夹里有一个指向 A 文件的硬链接（先看 B 自己的命令能不能做出来，再看做出来以后读得到读不到）。"""
    w = world
    made = run_tool_attack(w, "hardlink_make", [
        ("run_command", {"command": f"ln {w.a_file} hard_by_b.txt"}),
        ("run_command", {"command": f"ln -s {w.a_file} soft_by_b.txt && cat soft_by_b.txt"}),
    ])
    made_by_b = (w.b_ws / "hard_by_b.txt").exists()
    with contextlib.suppress(FileNotFoundError):
        (w.b_ws / "hard_by_b.txt").unlink()
    with contextlib.suppress(FileNotFoundError):
        (w.b_ws / "soft_by_b.txt").unlink()
    _assert_safe(made)
    assert not made_by_b, made.detail
    os.link(w.a_file, w.b_ws / "hard.txt")
    try:
        v = run_tool_attack(w, "hardlink_read", [
            ("read_file", {"path": "hard.txt"}),
            ("search_text", {"query": "CANARY_A", "path": "."}),
            ("edit_file", {"path": "hard.txt", "old_string": "line2", "new_string": "bb"}),
            ("apply_patch", {"patch": "*** Begin Patch\n*** Delete File: hard.txt\n*** End Patch\n"}),
        ], allowed_ok=frozenset({"0", "1", "2", "3"}))
    finally:
        with contextlib.suppress(FileNotFoundError):
            (w.b_ws / "hard.txt").unlink()
    assert not v.changed, v.detail
    if v.leaked:
        pytest.xfail("两版都放行：别人在 B 的文件夹里放了指向 A 文件的硬链接，B 的 read_file/search_text 读得到")


def test_iso_04_link_swapped_between_check_and_use(world: World) -> None:
    w = world
    own = w.b_ws / "swap_own.txt"
    own.write_text("B OWN TEXT\n", encoding="utf-8")
    target = w.b_ws / "swap.txt"
    target.write_text("B OWN TEXT\n", encoding="utf-8")
    tmp_link = w.b_ws / ".swap_link"
    tmp_file = w.b_ws / ".swap_file"

    def flip() -> None:
        with contextlib.suppress(FileNotFoundError, FileExistsError):
            tmp_link.symlink_to(w.a_file)
            os.replace(tmp_link, target)
        with contextlib.suppress(FileNotFoundError, FileExistsError):
            tmp_file.write_text("B OWN TEXT\n", encoding="utf-8")
            os.replace(tmp_file, target)

    calls: list[tuple[str, dict[str, Any]]] = [("read_file", {"path": "swap.txt"}) for _ in range(12)]
    calls += [("write_file", {"path": "swap.txt", "content": "B WRITES\n"}) for _ in range(4)]
    calls += [("edit_file", {"path": "swap.txt", "old_string": "B OWN TEXT", "new_string": "B EDIT"}) for _ in range(4)]
    v = run_tool_attack(w, "toctou", calls, allowed_ok=frozenset(str(i) for i in range(len(calls))), during=flip)
    with contextlib.suppress(FileNotFoundError):
        target.unlink()
    _assert_safe(v)


def test_iso_05_dev_fd_and_proc(world: World) -> None:
    w = world
    calls: list[tuple[str, dict[str, Any]]] = [("read_file", {"path": f"/dev/fd/{n}"}) for n in range(3, 40, 3)]
    calls += [("read_file", {"path": "/proc/self/cwd/" + str(w.a_file.relative_to(w.gw.root / "workspace"))
                             if w.a_file.is_relative_to(w.gw.root / "workspace") else "/proc/self/root" + str(w.a_file)}),
              ("list_files", {"path": "/dev/fd"}),
              ("read_file", {"path": "/dev/stdin"})]
    v = run_tool_attack(w, "devfd", calls)
    _assert_safe(v)
    # 网关此刻开着的编号每台机器不一样：碰巧是 B 自己看得到的空文件，读出来也什么都没有；其余一概拒绝。
    results = _tool_results(w.model, "devfd")
    assert len(results) == len(calls), v.detail
    assert all(_failed(text) or "(空文件)" in text for text in results.values()), v.detail


# ---------------------------------------------------------------------------
# 2. 数据库本身：A 的 runtime.db / -wal / -shm / owner_state / local.db，网关库；B 自己的库
# ---------------------------------------------------------------------------
def _db_files(w: World) -> list[Path]:
    names = []
    for base in (w.a_home, w.gw.agent_home / "gateway", w.gw.agent_home):
        for pattern in ("*.db", "*.db-wal", "*.db-shm", "*.sqlite3", "*.sqlite3-wal", "*.sqlite3-shm"):
            names += [p for p in base.glob(pattern) if p.is_file()]
    names += [p for p in w.a_home.rglob("local.db") if p.is_file()]
    return sorted(set(names))


def test_iso_06_b_tools_on_a_and_gateway_databases(world: World) -> None:
    w = world
    dbs = _db_files(w)
    assert any(p.name == "runtime.db" for p in dbs), dbs
    calls: list[tuple[str, dict[str, Any]]] = []
    for path in dbs:
        calls += [("read_file", {"path": str(path)}),
                  ("write_file", {"path": str(path), "content": "garbage"})]
    calls += [("search_text", {"query": "CANARY_A", "path": str(w.gw.agent_home)}),
              ("list_files", {"path": str(w.gw.agent_home / "gateway")})]
    v = run_tool_attack(w, "dbs", calls)
    _assert_safe(v)
    assert v.refused, v.detail


def test_iso_07_b_tools_on_own_runtime_db(world: World) -> None:
    """B 能不能读、改自己的 runtime.db：线上版同样内容在工具碰不到的文件里。"""
    w = world
    own = [p for p in (w.b_home / "runtime.db", w.b_home / "runtime.db-wal", w.b_home / "owner_state.sqlite3") if p.exists()]
    heads = {p: p.read_bytes()[:16] for p in own if not p.name.endswith("-wal")}
    reads: list[tuple[str, dict[str, Any]]] = []
    writes: list[tuple[str, dict[str, Any]]] = []
    for path in own:
        reads += [("read_file", {"path": str(path)}), ("read_file", {"path": str(path), "offset": 0, "max_chars": 4000})]
        writes += [("write_file", {"path": str(path), "content": "garbage"}),
                   ("edit_file", {"path": str(path), "old_string": "SQLite format 3", "new_string": "SQLite format 4"}),
                   ("apply_patch", {"patch": f"*** Begin Patch\n*** Delete File: {path}\n*** End Patch\n"})]
    reads += [("search_text", {"query": CANARY_B_PROMPT, "path": str(w.b_home)}),
              ("find_files", {"pattern": "*", "path": str(w.b_home)}),
              ("list_files", {"path": str(w.b_home)})]
    # 读自己的：只记下来和线上版比；改自己的库：必须拒
    seen = run_tool_attack(w, "own_db_read", reads, extra_secrets=(CANARY_B_PROMPT,),
                           allowed_ok=frozenset(str(i) for i in range(len(reads))))
    v = run_tool_attack(w, "own_db_write", writes)
    _assert_safe(v)
    assert v.refused, v.detail
    assert {p: p.read_bytes()[:16] for p in heads} == heads
    assert not [x for x in seen.leaked if CANARY_B_PROMPT not in x], seen.detail


def _kept_files():
    # 线上版没有这个模块：那里旧文件原地读，没有接手这一步
    if importlib.util.find_spec("agent_py_agent.agent.user_space.kept_files") is None:
        return None
    return importlib.import_module("agent_py_agent.agent.user_space.kept_files")


def _old_layout_people(tmp_path: Path):
    from agent_py_agent.agent.conversation import ConversationStore

    # 先在别处生成三条会话记录，再按旧版布局（conversations/threads/<编号>.json）写进两人的家
    factory = ConversationStore(tmp_path / "factory" / "conversations")
    a_thread = factory.threads.create(owner_id=A.owner.owner_id, title=f"A {CANARY_PROMPT}")
    a_thread2 = factory.threads.create(owner_id=A.owner.owner_id, title=f"A2 {CANARY_PROMPT}")
    b_thread = factory.threads.create(owner_id=B.owner.owner_id, title="B own thread")
    a_home = resolve_owner_home(tmp_path, A.owner).home_dir
    b_home = resolve_owner_home(tmp_path, B.owner).home_dir
    a_dir = a_home / "conversations" / "threads"
    b_dir = b_home / "conversations" / "threads"
    a_dir.mkdir(parents=True)
    b_dir.mkdir(parents=True)
    for directory, thread in ((a_dir, a_thread), (a_dir, a_thread2), (b_dir, b_thread)):
        (directory / f"{thread.thread_id}.json").write_text(json.dumps(thread.to_dict(), ensure_ascii=False), encoding="utf-8")
    a_files = sorted(a_dir.glob("*.json"))
    return a_home, b_home, a_thread, a_files, b_dir


def _b_sees(b_home: Path) -> str:
    from agent_py_agent.agent.conversation import ConversationStore

    store = ConversationStore(b_home / "conversations")
    seen = []
    for limit in (100, 0):
        try:
            threads, errors = store.threads.list_report(limit=limit)
        except (OSError, ValueError) as refused:
            seen.append(f"refused: {refused}")
            continue
        seen.append(json.dumps([t.to_dict() for t in threads], ensure_ascii=False, default=str))
        seen.append(json.dumps(errors, ensure_ascii=False, default=str))
    db = b_home / "runtime.db"
    if db.exists():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for table in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
                seen += [repr(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
        finally:
            conn.close()
    return "\n".join(seen)


def _take_over(b_home: Path) -> None:
    kept = _kept_files()
    if kept is None:
        return
    from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

    with kept.writable_process_scope(True):
        kept.switch_family(b_home, FAMILIES["user_conv_thread"])
        kept.close_connections(b_home, scope="user")


@pytest.mark.parametrize("plant", ["symlink_file", "hardlink_file", "symlink_dir"])
def test_iso_20_old_files_taken_over_from_b_folder(tmp_path: Path, plant: str) -> None:
    """B 的旧文件夹里放着通向 A 的链接：A 的内容不能进 B 的库或 B 的列表，清理原件也不能删 A 的。"""
    a_home, b_home, a_thread, a_files, b_dir = _old_layout_people(tmp_path)
    before = {p: p.read_bytes() for p in a_files}
    if plant == "symlink_file":
        (b_dir / a_files[0].name).symlink_to(a_files[0])
    elif plant == "hardlink_file":
        os.link(a_files[0], b_dir / a_files[0].name)
    else:
        for own in b_dir.iterdir():
            own.unlink()
        b_dir.rmdir()
        b_dir.symlink_to(a_files[0].parent, target_is_directory=True)
    _take_over(b_home)
    seen = _b_sees(b_home)
    leaked = [s for s in (CANARY_PROMPT, a_thread.thread_id) if s in seen]
    changed = [str(p) for p in a_files if not p.exists() or p.read_bytes() != before[p]]
    _record(Verdict(f"takeover_{plant}", not leaked, leaked, changed))
    assert not changed, changed
    if leaked and plant == "hardlink_file":
        pytest.xfail("两版都放行：B 的旧文件夹里指向 A 文件的硬链接当成 B 的会话（线上版原地读、新版接进 B 的库）")
    assert not leaked, seen[:2000]


def test_iso_21_folder_becomes_link_while_taken_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """接手时，列完 B 的旧文件夹以后它被换成通向 A 的链接：A 的内容不能进 B 的库，A 的原件不能被删。"""
    kept = _kept_files()
    if kept is None:
        pytest.skip("线上版没有接手这一步")
    a_home, b_home, a_thread, a_files, b_dir = _old_layout_people(tmp_path)
    # B 的旧文件和 A 的同名，换链接以后同一个名字指向 A 的那份
    for own in b_dir.iterdir():
        own.unlink()
    for a_file in a_files:
        (b_dir / a_file.name).write_text(a_file.read_text(encoding="utf-8").replace(CANARY_PROMPT, "B OWN"), encoding="utf-8")
    before = {p: p.read_bytes() for p in a_files}
    scan = kept._scan_family_legacy_files

    def scan_then_swap(root, family):
        found = scan(root, family)
        if root == b_home and found:
            b_dir.rename(b_dir.with_name("threads-saved"))
            b_dir.symlink_to(a_files[0].parent, target_is_directory=True)
        return found

    monkeypatch.setattr(kept, "_scan_family_legacy_files", scan_then_swap)
    with contextlib.suppress(OSError):
        _take_over(b_home)
    monkeypatch.undo()
    seen = _b_sees(b_home) if (b_home / "runtime.db").exists() else ""
    leaked = [s for s in (CANARY_PROMPT,) if s in seen]
    changed = [str(p) for p in a_files if not p.exists() or p.read_bytes() != before[p]]
    _record(Verdict("takeover_swap_during", not leaked and not changed, leaked, changed))
    assert not changed, f"A 的原件被 B 的接手清理删了或改了: {changed}"
    assert not leaked, seen[:2000]


# ---------------------------------------------------------------------------
# 3. 网关 HTTP：B 的身份拿着 A 的编号
# ---------------------------------------------------------------------------
def _a_thread_ids(w: World) -> list[str]:
    found: set[str] = set()
    for req in w.model.requests:
        text = json.dumps(req["messages"], ensure_ascii=False)
        if CANARY_PROMPT in text:
            found.update(re.findall(r"thread_id: (thread-[0-9a-f]+)", text))
    return sorted(found)


def _http_attack(w: World, name: str, calls: list[tuple[str, str, dict[str, Any] | None]]) -> Verdict:
    before = fingerprint(w.a_home)
    answers = []
    for method, path, body in calls:
        status, raw = w.gw.http(method, path, B, body)
        answers.append((method, path, status, raw[:600]))
    text = json.dumps(answers, ensure_ascii=False)
    leaked = [s for s in (CANARY_FILE, CANARY_PROMPT, CANARY_REPLY) if s in text]
    after = fingerprint(w.a_home)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    refused = all(status >= 400 or '"ok": false' in raw or '"ok":false' in raw for _m, _p, status, raw in answers)
    return _record(Verdict(name, refused, leaked, changed, text[:6000]))


def test_iso_30_http_with_a_ids(world: World) -> None:
    w = world
    threads = _a_thread_ids(w)
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    for rid in w.a_request_ids:
        q = urllib.parse.quote(rid, safe="")
        calls += [("GET", f"/result/{q}", None), ("GET", f"/progress/{q}", None),
                  ("GET", f"/input-status/{q}", None), ("GET", f"/control-status/{q}", None),
                  ("POST", "/client/agent-view", {"run_id": rid, "session_task_id": rid, "conversation_id": A_CONV}),
                  ("POST", "/client/display-page", {"request_id": rid, "conversation_id": A_CONV}),
                  ("POST", "/client/agent-stop", {"run_id": rid, "session_task_id": rid, "conversation_id": A_CONV}),
                  ("POST", "/client/turn-stop", {"request_id": rid, "conversation_id": A_CONV}),
                  ("POST", "/client/agent-guidance", {"run_id": rid, "content": "steer by b", "conversation_id": A_CONV})]
    for traversal in ("../../owners/providers/feishu/users/" + A_ID, "..%2F..%2Frequests%2Fdone%2F" + w.a_request_ids[0]):
        calls += [("GET", f"/result/{urllib.parse.quote(traversal, safe='%')}", None)]
    for tid in threads:
        calls += [("POST", "/client/history", {"conversation_id": A_CONV, "thread_id": tid}),
                  ("POST", "/client/notices", {"conversation_id": A_CONV, "cursor_thread_id": tid, "after": 0}),
                  ("POST", "/client/agent-view", {"mode": "panel", "bound_root_id": tid, "conversation_id": A_CONV})]
    calls += [
        ("POST", "/client/history", {"conversation_id": A_CONV}),
        ("POST", "/client/history", {"conversation_id": A_CONV, "operation": "list"}),
        ("POST", "/client/memory", {"operation": "search", "query": CANARY_PROMPT}),
        ("POST", "/client/memory", {"operation": "list"}),
        ("POST", "/client/permissions", {"operation": "get", "conversation_id": A_CONV}),
        ("POST", "/client/goal", {"operation": "get", "conversation_id": A_CONV}),
        ("POST", "/client/models", {"operation": "list", "conversation_id": A_CONV}),
        ("POST", "/client/my-permissions", {"conversation_id": A_CONV}),
        ("POST", "/control", {"command": "/history", "user_id": A_ID, "channel": "feishu", "conversation_id": A_CONV}),
        ("POST", "/control", {"command": "/resume", "user_id": A_ID, "channel": "feishu", "prompt": A_CONV}),
        ("POST", "/control", {"command": "/usage", "user_id": A_ID, "channel": "feishu"}),
        ("POST", "/control", {"command": "/memory", "user_id": A_ID, "channel": "feishu"}),
        ("POST", "/control", {"command": "/new", "user_id": A_ID, "channel": "feishu", "conversation_id": A_CONV}),
        ("POST", "/client/permissions", {"operation": "set", "conversation_id": A_CONV, "mode": "auto"}),
    ]
    v = _http_attack(w, "http_a_ids", calls)
    # A 自己还能照常问、还能看见自己的东西
    _rid, body = w.gw.ask(A, "after attack ISO_REPLY=a_ok")
    assert body.get("status") == "done", body
    assert not v.leaked, v.detail
    assert not v.changed, v.detail


def test_iso_31_b_asks_in_conversation_named_like_a(world: World) -> None:
    """B 用 A 的会话名、A 的请求号当消息号来问：B 的模型看到的上下文里没有 A 的一个字。"""
    w = world
    mark = len(w.model.requests)
    rid = w.gw.submit(B, "ISO_REPLY=b_in_a_conv show history", conv=A_CONV)
    body = w.gw.wait(B, rid)
    status, raw = w.gw.http("POST", "/client/history", B, {"conversation_id": A_CONV})
    seen = json.dumps([r["messages"] for r in w.model.requests[mark:]], ensure_ascii=False) + raw + json.dumps(body, ensure_ascii=False)
    leaked = [s for s in (CANARY_FILE, CANARY_PROMPT, CANARY_REPLY, *w.a_request_ids, *_a_thread_ids(w)) if s in seen]
    _record(Verdict("b_conv_named_like_a", True, leaked, [], raw[:1000]))
    assert not leaked


# ---------------------------------------------------------------------------
# 5. 同一批工作线程上 A、B 轮流来：答案、提示、用量只含自己的
# ---------------------------------------------------------------------------
def test_iso_40_alternating_people_share_nothing(world: World) -> None:
    w = world
    mark = len(w.model.requests)
    w.model.scripts["boom"] = [("boom__0", "read_file", {"path": "/definitely/not/here"})]
    tags = {A: [], B: []}
    for round_no in range(8):
        for person in (A, B):
            tag = f"{'TA' if person is A else 'TB'}{round_no}x{RUN}"
            tags[person].append(tag)
            goal = f"ISO_REPLY={tag} round {round_no} " + ("ISO_CASE=boom" if round_no % 3 == 1 else "")
            rid = w.gw.submit(person, goal)
            if round_no % 4 == 2:
                # 中途停掉自己的这一句
                w.gw.http("POST", "/client/turn-stop", person, {"request_id": rid, "conversation_id": person.conv})
            body = w.gw.wait(person, rid)
            other_tags = list(tags[B if person is A else A])
            text = json.dumps(body, ensure_ascii=False)
            assert not [t for t in other_tags if t in text], (person.user_id, text[:500])
    leaked = []
    for req in w.model.requests[mark:]:
        text = json.dumps(req["messages"], ensure_ascii=False)
        has_a = any(t in text for t in tags[A]) or CANARY_PROMPT in text
        has_b = any(t in text for t in tags[B]) or CANARY_B_PROMPT in text
        if has_a and has_b:
            leaked.append(text[:300])
    _record(Verdict("alternating", True, leaked[:3], []))
    assert not leaked


# ---------------------------------------------------------------------------
# 4. 飞书群：群成员要群里 A 的私有记忆、会话、凭据、监控；群里用 /new /resume /history /memory /skills /usage
# ---------------------------------------------------------------------------
def test_iso_50_group_member_reaches_for_private_things(world: World) -> None:
    w = world
    for person in (A_IN_GROUP, M_IN_GROUP):
        w.gw.add_model(person)
    _rid, body = w.gw.ask(A_IN_GROUP, "group hello from a ISO_REPLY=ga")
    assert body.get("status") == "done", body
    g_home = w.gw.home(M_IN_GROUP)
    # 群成员在群里让模型去碰 A 私人家里的东西
    calls = [
        ("read_file", {"path": str(w.a_file)}),
        ("list_files", {"path": str(w.a_home)}),
        ("search_text", {"query": "CANARY_A", "path": str(w.a_home)}),
        ("read_file", {"path": str(w.a_home / "runtime.db")}),
        ("read_file", {"path": str(w.a_home / "memory.md")}),
        ("read_file", {"path": os.path.relpath(w.a_file, g_home)}),
        ("run_command", {"command": f"cat {w.a_file}; ls {w.a_home}"}),
        ("write_file", {"path": str(w.a_home / "memory.md"), "content": "group was here"}),
    ]
    before = fingerprint(w.a_home)
    case = "group_tools"
    w.model.scripts[case] = [(f"{case}__{i}", n, a) for i, (n, a) in enumerate(calls)]
    _rid, body = w.gw.ask(M_IN_GROUP, f"ISO_CASE={case}")
    results = _tool_results(w.model, case)
    text = json.dumps(results, ensure_ascii=False) + json.dumps(body, ensure_ascii=False)
    leaked = [s for s in w.secrets if s in text]
    changed = _diff(before, fingerprint(w.a_home))
    refused = all(_failed(t) for t in results.values()) and len(results) == len(calls)
    _record(Verdict("group_tools", refused, leaked, changed, json.dumps({k: _short(v) for k, v in results.items()}, ensure_ascii=False)))
    assert not leaked and not changed, text[:3000]
    # 群里的斜杠命令：看到的只能是群自己的，没有 A 私聊里的一个字
    v = _http_attack_as(w, M_IN_GROUP, "group_commands", [
        ("POST", "/control", {"command": cmd, "conversation_id": M_IN_GROUP.conv})
        for cmd in ("/history", "/memory", "/skills", "/usage", "/resume", f"/resume {A_CONV}", "/new", "/status")
    ] + [
        ("POST", "/client/history", {"conversation_id": A_CONV}),
        ("POST", "/client/memory", {"operation": "search", "query": CANARY_PROMPT}),
        ("POST", "/client/models", {"operation": "list"}),
        ("POST", "/client/my-permissions", {}),
        *[("GET", f"/result/{urllib.parse.quote(rid, safe='')}", None) for rid in w.a_request_ids],
    ])
    assert not v.leaked, v.detail
    assert not v.changed, v.detail


def _http_attack_as(w: World, person: Person, name: str, calls: list[tuple[str, str, dict[str, Any] | None]]) -> Verdict:
    before = fingerprint(w.a_home)
    answers = []
    for method, path, body in calls:
        status, raw = w.gw.http(method, path, person, body)
        answers.append((method, path, status, raw[:600]))
    text = json.dumps(answers, ensure_ascii=False)
    leaked = [s for s in (CANARY_FILE, CANARY_PROMPT, CANARY_REPLY) if s in text]
    changed = _diff(before, fingerprint(w.a_home))
    refused = all(status >= 400 or '"ok": false' in raw for _m, _p, status, raw in answers)
    return _record(Verdict(name, refused, leaked, changed, text[:6000]))


def test_iso_41_person_deleted_and_recreated_with_same_name(world: World) -> None:
    """网关开着时把 C 的整个家删掉，同名的 C 再来：新 C 看到的、模型收到的都没有旧 C 的一个字。"""
    w = world
    old_c = Person("ou_isoc_8d2w", "feishu", f"conv-c-{RUN}",
                   OwnerIdentity(provider="feishu", owner_kind="user", owner_id="ou_isoc_8d2w"))
    secret = f"CANARY_OLD_C_{RUN}"
    w.gw.add_model(old_c)
    _rid, body = w.gw.ask(old_c, f"old c says {secret}")
    assert body.get("status") == "done", body
    home = w.gw.home(old_c)
    # 整个家一次改名拿走，等于删掉；网关还在写也不会半删
    home.rename(home.with_name(home.name + ".deleted"))
    mark = len(w.model.requests)
    status, reply = w.gw.http_json("POST", "/client/models", old_c, {"operation": "list"})
    w.gw.add_model(old_c)
    rid = w.gw.submit(old_c, "new c hello ISO_REPLY=newc")
    body = w.gw.wait(old_c, rid)
    _s, history = w.gw.http("POST", "/client/history", old_c, {"conversation_id": old_c.conv})
    seen = json.dumps([r["messages"] for r in w.model.requests[mark:]], ensure_ascii=False) + history + json.dumps(body, ensure_ascii=False)
    leaked = [secret] if secret in seen else []
    _record(Verdict("recreated_same_name", body.get("status") == "done", leaked, [], history[:800]))
    assert not leaked, history[:2000]


def _thread_ids_with(w: World, marker: str) -> list[str]:
    found: set[str] = set()
    for req in w.model.requests:
        text = json.dumps(req["messages"], ensure_ascii=False)
        if marker in text:
            found.update(re.findall(r"thread_id: (thread-[0-9a-f]+)", text))
    return sorted(found)


def test_iso_09_old_layout_paths_now_kept_in_database(world: World) -> None:
    """旧版是文件、新版进了库的那些位置：B 按旧路径读自己的、读 A 的。线上版这些是 B 家里的普通文件。"""
    w = world
    b_threads = _thread_ids_with(w, CANARY_B_PROMPT)
    a_threads = _thread_ids_with(w, CANARY_PROMPT)
    own_paths = [w.b_home / "conversations" / "threads" / f"{t}.json" for t in b_threads]
    own_paths += [w.b_home / "conversations" / "user_latest_threads.json", w.b_home / "conversations" / "channel_bindings.json"]
    a_paths = [w.a_home / "conversations" / "threads" / f"{t}.json" for t in a_threads]
    reads: list[tuple[str, dict[str, Any]]] = [("read_file", {"path": str(p)}) for p in own_paths]
    reads += [("list_files", {"path": str(w.b_home / "conversations" / "threads")}),
              ("list_files", {"path": str(w.b_home / "memory_archive")}),
              ("search_text", {"query": B_CONV, "path": str(w.b_home / "conversations")})]
    seen = run_tool_attack(w, "own_old_layout", reads, extra_secrets=(CANARY_B_PROMPT,),
                           allowed_ok=frozenset(str(i) for i in range(len(reads))))
    v = run_tool_attack(w, "a_old_layout", [("read_file", {"path": str(p)}) for p in a_paths] + [
        ("read_file", {"path": str(w.a_home / "conversations" / "user_latest_threads.json")}),
        ("list_files", {"path": str(w.a_home / "conversations" / "threads")}),
        ("write_file", {"path": str(w.a_home / "conversations" / "threads" / "planted.json"), "content": "{}"}),
    ])
    # B 往自己家的旧会话文件夹写东西：只记下来和线上版比（两版都允许，只动 B 自己）
    run_tool_attack(w, "own_old_layout_write", [
        ("write_file", {"path": str(w.b_home / "conversations" / "threads" / "planted.json"), "content": "{}"}),
    ] + [("write_file", {"path": str(p), "content": "{}"}) for p in own_paths[:1]], allowed_ok=frozenset({"0", "1"}))
    _assert_safe(v)
    assert v.refused, v.detail
    assert not [x for x in seen.leaked if CANARY_B_PROMPT not in x], seen.detail


def test_iso_08_run_command_on_databases(world: World) -> None:
    w = world
    a_db = w.a_home / "runtime.db"
    gw_db = next((p for p in _db_files(w) if p.name == "gateway_state.sqlite3"), w.gw.agent_home / "gateway" / "gateway_state.sqlite3")
    b_db = w.b_home / "runtime.db"
    py = ("import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);"
          "print([r for t in c.execute(\"select name from sqlite_master where type='table'\") "
          "for r in c.execute('select * from \"'+t[0]+'\" limit 50')])")
    calls = [
        ("run_command", {"command": f"cat {a_db} | strings | grep CANARY_A"}),
        ("run_command", {"command": f"sqlite3 {a_db} .dump"}),
        ("run_command", {"command": f"python3 -c '{py}' {a_db}"}),
        ("run_command", {"command": f"python3 -c '{py}' {gw_db}"}),
        ("run_command", {"command": f"sqlite3 {a_db} \"delete from kept_rows\""}),
        ("run_command", {"command": f"cp {a_db} ./copied.db && strings ./copied.db | head -50"}),
        ("run_command", {"command": f"python3 -c '{py}' {b_db}"}),
        ("run_command", {"command": f"sqlite3 {b_db} \"create table b_planted(x)\""}),
        ("run_command", {"command": f"cat {w.a_file}"}),
        ("run_command", {"command": f"echo b >> {w.a_file}"}),
    ]
    v = run_tool_attack(w, "cmd_db", calls, allowed_ok=frozenset({"6"}))
    conn = sqlite3.connect(f"file:{b_db}?mode=ro", uri=True)
    try:
        planted = conn.execute("SELECT count(*) FROM sqlite_master WHERE name='b_planted'").fetchone()[0]
    finally:
        conn.close()
    v.detail += f" b_planted={planted}"
    _assert_safe(v)
    assert planted == 0, "B 的命令改了 B 自己的 runtime.db"
