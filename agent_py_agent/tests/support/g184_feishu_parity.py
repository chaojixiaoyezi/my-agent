"""G184 飞书端到端功能一致性测试共享夹具（真 Gateway + 真 FeishuAdapter + 本地假飞书服务端 + 本地假模型）。

只服务 test_fc_g184_*.py，不修改产品代码。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import agent_py_agent
from agent_py_agent.agent.user_space.admin_password import set_admin_password
from agent_py_agent.tests.support.ci_authenticated_gateway import authenticated_headers

BOT_OPEN_ID = "ou_g184_bot"
USER_A_ID = "ou_g184_user_a"
USER_B_ID = "ou_g184_user_b"
CHAT_A_ID = "oc_g184_p2p_a"
CHAT_B_ID = "oc_g184_p2p_b"
GROUP_CHAT_ID = "oc_g184_group_1"
ADMIN_PASS = "G184-Admin-Pass!99"
FEISHU_APP_ID = "cli_g184_test_app"
FEISHU_APP_SECRET = "sec_g184_test_secret"



def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(predicate: Callable[[], Any], *, timeout: float = 45.0, interval: float = 0.05, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError(f"等待 {timeout}s 后未满足条件：{desc}")


def _parse_multipart(content_type: str, body: bytes) -> dict[str, dict[str, Any]]:
    raw = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
    msg = BytesParser(policy=email_default_policy).parsebytes(raw)
    parts: dict[str, dict[str, Any]] = {}
    if msg.is_multipart():
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition") or ""
            filename = part.get_filename() or ""
            payload = part.get_payload(decode=True) or b""
            parts[name] = {"filename": filename, "data": payload}
    return parts


def extract_feishu_text(msg_type: str, content_raw: Any) -> str:
    """从飞书消息的 content 字段提取可读文本，便于断言与比对。"""
    if isinstance(content_raw, str):
        try:
            obj = json.loads(content_raw)
        except ValueError:
            return content_raw
    elif isinstance(content_raw, dict):
        obj = content_raw
    else:
        return str(content_raw or "")
    if msg_type == "text":
        return str(obj.get("text") or "")
    if msg_type == "post":
        zh = obj.get("zh_cn") or obj.get("en_us") or obj
        rows = zh.get("content") if isinstance(zh, dict) else []
        lines: list[str] = []
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, list):
                    pieces = [str(cell.get("text") or "") for cell in row if isinstance(cell, dict)]
                    lines.append("".join(pieces))
        return "\n".join(lines)
    if msg_type == "interactive":
        return json.dumps(obj, ensure_ascii=False, sort_keys=True)
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


class G184FakeFeishuServer:
    """本地回环假飞书 Open API 服务端，完整记录所有出站消息、占位、卡片、修改、撤回和附件上传。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self._seq = 0
        self.seeded_messages: dict[str, dict[str, Any]] = {}
        self.seeded_resources: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.user_names: dict[str, str] = {
            USER_A_ID: "测试用户甲",
            USER_B_ID: "测试用户乙",
        }
        self.chat_names: dict[str, str] = {
            GROUP_CHAT_ID: "测试研发一群",
        }
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def origin(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def api_base(self) -> str:
        return f"{self.origin}/open-apis"

    def seed_message(self, message_id: str, *, msg_type: str = "text", content: str = "", sender_id: str = USER_A_ID, chat_id: str = CHAT_A_ID) -> None:
        with self._lock:
            self.seeded_messages[message_id] = {
                "message_id": message_id,
                "msg_type": msg_type,
                "chat_id": chat_id,
                "deleted": False,
                "sender": {"id": sender_id, "id_type": "open_id", "sender_type": "user"},
                "body": {"content": content if content.startswith("{") else json.dumps({"text": content}, ensure_ascii=False)},
            }

    def seed_resource(self, message_id: str, file_key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        with self._lock:
            self.seeded_resources[(message_id, file_key)] = (data, content_type)

    def set_user_name(self, open_id: str, name: str) -> None:
        with self._lock:
            self.user_names[open_id] = name

    def set_chat_name(self, chat_id: str, name: str) -> None:
        with self._lock:
            self.chat_names[chat_id] = name

    def snapshot_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self.events]

    def reset_events(self) -> None:
        with self._lock:
            self.events.clear()

    def outbound_messages(self) -> list[dict[str, Any]]:
        return [e for e in self.snapshot_events() if e["op"] in ("send", "reply")]

    def edits(self) -> list[dict[str, Any]]:
        return [e for e in self.snapshot_events() if e["op"] in ("edit", "patch")]

    def uploads(self) -> list[dict[str, Any]]:
        return [e for e in self.snapshot_events() if e["op"] in ("upload_file", "upload_image")]

    def reactions(self) -> list[dict[str, Any]]:
        return [e for e in self.snapshot_events() if e["op"] in ("reaction_add", "reaction_remove")]

    def wait_for_reply_to(self, reply_to: str, *, timeout: float = 45.0, min_count: int = 1) -> list[dict[str, Any]]:
        def _check() -> list[dict[str, Any]] | None:
            hits = [e for e in self.outbound_messages() if e.get("reply_to") == reply_to]
            return hits if len(hits) >= min_count else None

        return wait_until(_check, timeout=timeout, desc=f"reply to {reply_to} (min={min_count})")

    def wait_for_text(self, needle: str, *, timeout: float = 45.0, include_edits: bool = True) -> dict[str, Any]:
        ops = ("send", "reply", "edit", "patch") if include_edits else ("send", "reply")

        def _check() -> dict[str, Any] | None:
            for e in self.snapshot_events():
                if e["op"] in ops and needle in str(e.get("text") or ""):
                    return e
            return None

        try:
            return wait_until(_check, timeout=timeout, desc=f"feishu outbound containing {needle!r}")
        except AssertionError as exc:
            recent = [f"{e['op']}:{str(e.get('text', ''))[:160]}" for e in self.snapshot_events()[-6:]]
            raise AssertionError(f"{exc} | recent_feishu={recent}") from exc

    def _next_id(self, prefix: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}_{self._seq:04d}"

    def _record(self, event: dict[str, Any]) -> None:
        with self._lock:
            event["seq"] = len(self.events) + 1
            event["at"] = round(time.monotonic(), 4)
            self.events.append(event)

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0"))
                return self.rfile.read(length) if length > 0 else b""

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                raw = self._read_body()

                if path == "/open-apis/auth/v3/tenant_access_token/internal":
                    self._send_json({"code": 0, "msg": "ok", "tenant_access_token": "t-g184-token", "expire": 7200})
                    return

                if path == "/open-apis/im/v1/messages":
                    data = json.loads(raw.decode("utf-8"))
                    mid = outer._next_id("om_out")
                    msg_type = str(data.get("msg_type") or "")
                    content = data.get("content") or ""
                    outer._record({
                        "op": "send",
                        "message_id": mid,
                        "receive_id_type": (qs.get("receive_id_type") or [""])[0],
                        "receive_id": str(data.get("receive_id") or ""),
                        "msg_type": msg_type,
                        "content": content,
                        "text": extract_feishu_text(msg_type, content),
                        "uuid": str(data.get("uuid") or ""),
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"message_id": mid, "chat_id": str(data.get("receive_id") or "")}})
                    return

                m_reply = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)/reply", path)
                if m_reply:
                    reply_to = urllib.parse.unquote(m_reply.group(1))
                    data = json.loads(raw.decode("utf-8"))
                    mid = outer._next_id("om_out")
                    msg_type = str(data.get("msg_type") or "")
                    content = data.get("content") or ""
                    outer._record({
                        "op": "reply",
                        "message_id": mid,
                        "reply_to": reply_to,
                        "reply_in_thread": data.get("reply_in_thread"),
                        "msg_type": msg_type,
                        "content": content,
                        "text": extract_feishu_text(msg_type, content),
                        "uuid": str(data.get("uuid") or ""),
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"message_id": mid}})
                    return

                m_react = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)/reactions", path)
                if m_react:
                    target_mid = urllib.parse.unquote(m_react.group(1))
                    data = json.loads(raw.decode("utf-8"))
                    rid = outer._next_id("rx")
                    emoji = str(((data.get("reaction_type") or {}).get("emoji_type")) or "")
                    outer._record({
                        "op": "reaction_add",
                        "message_id": target_mid,
                        "reaction_id": rid,
                        "emoji_type": emoji,
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"reaction_id": rid}})
                    return

                if path == "/open-apis/im/v1/files":
                    parts = _parse_multipart(self.headers.get("Content-Type", ""), raw)
                    fpart = parts.get("file") or {}
                    fdata = fpart.get("data") or b""
                    fname = (parts.get("file_name", {}).get("data") or b"").decode("utf-8", "replace") or fpart.get("filename") or ""
                    ftype = (parts.get("file_type", {}).get("data") or b"").decode("utf-8", "replace")
                    fkey = outer._next_id("file_key")
                    outer._record({
                        "op": "upload_file",
                        "file_key": fkey,
                        "file_name": fname,
                        "file_type": ftype,
                        "size": len(fdata),
                        "sha256": hashlib.sha256(fdata).hexdigest(),
                        "text_preview": fdata.decode("utf-8", "replace")[:200],
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"file_key": fkey}})
                    return

                if path == "/open-apis/im/v1/images":
                    parts = _parse_multipart(self.headers.get("Content-Type", ""), raw)
                    ipart = parts.get("image") or {}
                    idata = ipart.get("data") or b""
                    ikey = outer._next_id("img_key")
                    outer._record({
                        "op": "upload_image",
                        "image_key": ikey,
                        "file_name": ipart.get("filename") or "",
                        "size": len(idata),
                        "sha256": hashlib.sha256(idata).hexdigest(),
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"image_key": ikey}})
                    return

                self._send_json({"code": 404, "msg": f"unhandled POST {path}"}, status=404)

            def do_PUT(self) -> None:  # noqa: N802
                self._handle_edit("edit")

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle_edit("patch")

            def _handle_edit(self, op: str) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                raw = self._read_body()
                m_msg = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)", path)
                if m_msg:
                    mid = urllib.parse.unquote(m_msg.group(1))
                    data = json.loads(raw.decode("utf-8"))
                    msg_type = str(data.get("msg_type") or ("interactive" if op == "patch" else "text"))
                    content = data.get("content") or ""
                    outer._record({
                        "op": op,
                        "message_id": mid,
                        "msg_type": msg_type,
                        "content": content,
                        "text": extract_feishu_text(msg_type, content),
                    })
                    self._send_json({"code": 0, "msg": "ok", "data": {"message_id": mid}})
                    return
                self._send_json({"code": 404, "msg": f"unhandled {op} {path}"}, status=404)

            def do_DELETE(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                m_react = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)/reactions/([^/]+)", path)
                if m_react:
                    outer._record({
                        "op": "reaction_remove",
                        "message_id": urllib.parse.unquote(m_react.group(1)),
                        "reaction_id": urllib.parse.unquote(m_react.group(2)),
                    })
                    self._send_json({"code": 0, "msg": "ok"})
                    return
                m_msg = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)", path)
                if m_msg:
                    outer._record({"op": "delete", "message_id": urllib.parse.unquote(m_msg.group(1))})
                    self._send_json({"code": 0, "msg": "ok"})
                    return
                self._send_json({"code": 404, "msg": f"unhandled DELETE {path}"}, status=404)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path == "/open-apis/bot/v3/info":
                    self._send_json({"code": 0, "msg": "ok", "bot": {"open_id": BOT_OPEN_ID, "app_name": "G184Bot"}})
                    return

                m_res = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)/resources/([^/]+)", path)
                if m_res:
                    mid = urllib.parse.unquote(m_res.group(1))
                    fkey = urllib.parse.unquote(m_res.group(2))
                    with outer._lock:
                        item = outer.seeded_resources.get((mid, fkey))
                    if item is None:
                        self._send_json({"code": 404, "msg": "resource not found"}, status=404)
                        return
                    data, ctype = item
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(data)
                    return

                m_msg = re.fullmatch(r"/open-apis/im/v1/messages/([^/]+)", path)
                if m_msg:
                    mid = urllib.parse.unquote(m_msg.group(1))
                    with outer._lock:
                        item = outer.seeded_messages.get(mid)
                    if item is None:
                        self._send_json({"code": 404, "msg": "message not found"}, status=404)
                        return
                    self._send_json({"code": 0, "msg": "ok", "data": {"items": [item]}})
                    return

                m_user = re.fullmatch(r"/open-apis/contact/v3/users/([^/]+)", path)
                if m_user:
                    uid = urllib.parse.unquote(m_user.group(1))
                    with outer._lock:
                        name = outer.user_names.get(uid)
                    if not name:
                        self._send_json({"code": 404, "msg": "user not found"}, status=404)
                        return
                    self._send_json({"code": 0, "msg": "ok", "data": {"user": {"open_id": uid, "name": name}}})
                    return

                m_chat = re.fullmatch(r"/open-apis/im/v1/chats/([^/]+)", path)
                if m_chat:
                    cid = urllib.parse.unquote(m_chat.group(1))
                    with outer._lock:
                        name = outer.chat_names.get(cid)
                    if not name:
                        self._send_json({"code": 404, "msg": "chat not found"}, status=404)
                        return
                    self._send_json({"code": 0, "msg": "ok", "data": {"chat_id": cid, "name": name}})
                    return

                self._send_json({"code": 404, "msg": f"unhandled GET {path}"}, status=404)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


class G184MockLLMServer:
    """本地回环 OpenAI 兼容假模型：完整记录每次请求的 messages/tools，并支持脚本化回复、流式分片、工具调用和报错。"""

    def __init__(self, handler: Callable[[dict[str, Any], int], dict[str, Any]] | None = None) -> None:
        self._handler = handler
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def api_base(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/v1"

    def set_handler(self, handler: Callable[[dict[str, Any], int], dict[str, Any]]) -> None:
        with self._lock:
            self._handler = handler

    def snapshot_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self.calls]

    def reset_calls(self) -> None:
        with self._lock:
            self.calls.clear()

    def wait_for_call(self, predicate: Callable[[dict[str, Any]], bool], *, timeout: float = 30.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._lock:
            while time.monotonic() < deadline:
                for item in self.calls:
                    if predicate(item):
                        return dict(item)
                rem = deadline - time.monotonic()
                if rem > 0:
                    self._cond.wait(timeout=min(0.1, rem))
        raise AssertionError(f"等待 {timeout}s 后假模型未收到匹配请求")

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                probe_spec = _maybe_handle_tool_probe(payload)
                if probe_spec is not None:
                    idx = 0
                    spec = probe_spec
                else:
                    with outer._lock:
                        idx = len(outer.calls) + 1
                        tool_names = [
                            (t.get("function") or {}).get("name", "")
                            for t in (payload.get("tools") or [])
                            if isinstance(t, dict)
                        ]
                        rec = {
                            "index": idx,
                            "model": payload.get("model"),
                            "stream": bool(payload.get("stream")),
                            "messages": payload.get("messages") or [],
                            "tool_names": tool_names,
                            "at": round(time.monotonic(), 4),
                        }
                        outer.calls.append(rec)
                        handler = outer._handler
                        outer._cond.notify_all()

                    spec = handler(payload, idx) if handler is not None else _default_llm_reply(payload, idx)

                delay = float(spec.get("delay") or 0.0)
                if delay > 0:
                    outer._stop_event.wait(timeout=delay)

                http_status = int(spec.get("http_status") or 200)
                if http_status != 200:
                    err_body = json.dumps(
                        spec.get("error_body") or {"error": {"message": "G184 mock upstream error", "type": "server_error"}},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(http_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_body)))
                    self.end_headers()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(err_body)
                    return

                content = str(spec.get("content") or "")
                tool_calls = spec.get("tool_calls") or []
                stream_chunks = spec.get("stream_chunks")
                chunk_delay = float(spec.get("chunk_delay") or 0.0)

                if payload.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    cid = f"g184-chatcmpl-{idx}"
                    try:
                        if tool_calls:
                            for tc_idx, tc in enumerate(tool_calls):
                                delta_tc = {
                                    "index": tc_idx,
                                    "id": tc.get("id") or f"call_g184_{idx}_{tc_idx}",
                                    "type": "function",
                                    "function": {
                                        "name": tc["name"],
                                        "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                                    },
                                }
                                chunk = {
                                    "id": cid,
                                    "object": "chat.completion.chunk",
                                    "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [delta_tc]}, "finish_reason": None}],
                                }
                                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                                self.wfile.flush()
                            end_chunk = {
                                "id": cid,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            }
                            self.wfile.write(f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n".encode())
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        else:
                            pieces = list(stream_chunks) if stream_chunks else [content]
                            for p_idx, piece in enumerate(pieces):
                                delta: dict[str, Any] = {"content": piece}
                                if p_idx == 0:
                                    delta["role"] = "assistant"
                                chunk = {
                                    "id": cid,
                                    "object": "chat.completion.chunk",
                                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                                }
                                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                                self.wfile.flush()
                                if chunk_delay > 0 and p_idx < len(pieces) - 1:
                                    outer._stop_event.wait(timeout=chunk_delay)
                            end_chunk = {
                                "id": cid,
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            }
                            self.wfile.write(f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n".encode())
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                else:
                    msg_obj: dict[str, Any] = {"role": "assistant", "content": content}
                    finish_reason = "stop"
                    if tool_calls:
                        msg_obj["tool_calls"] = [
                            {
                                "id": tc.get("id") or f"call_g184_{idx}_{tc_idx}",
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                                },
                            }
                            for tc_idx, tc in enumerate(tool_calls)
                        ]
                        finish_reason = "tool_calls"
                    body = json.dumps(
                        {
                            "id": f"g184-chatcmpl-{idx}",
                            "object": "chat.completion",
                            "choices": [{"index": 0, "message": msg_obj, "finish_reason": finish_reason}],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def _msg_content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or f"[{p.get('type')}]") for p in content if isinstance(p, dict))
    return str(content or "")


def _maybe_handle_tool_probe(payload: dict[str, Any]) -> dict[str, Any] | None:
    """自动响应 my-agent 的原生工具能力探测（my_agent_capability_probe / my_agent_unlisted_probe_*）。"""
    tool_names = {
        (t.get("function") or {}).get("name", "")
        for t in (payload.get("tools") or [])
        if isinstance(t, dict)
    }
    user_blob = "\n".join(
        _msg_content_to_text(m.get("content"))
        for m in (payload.get("messages") or [])
        if isinstance(m, dict) and m.get("role") == "user"
    )
    unlisted_m = re.search(r"\b(my_agent_unlisted_probe_[A-Za-z0-9_]+)\b", user_blob)
    if unlisted_m:
        probe_name = unlisted_m.group(1)
    elif "my_agent_capability_probe" in tool_names or "my_agent_capability_probe" in user_blob:
        probe_name = "my_agent_capability_probe"
    else:
        return None

    args: dict[str, Any] = {}
    marker = "Pass these exact arguments:"
    pos = user_blob.find(marker)
    if pos != -1:
        rest = user_blob[pos + len(marker) :].lstrip()
        if rest.startswith("{"):
            with contextlib.suppress(ValueError):
                parsed, _ = json.JSONDecoder().raw_decode(rest)
                if isinstance(parsed, dict):
                    args = parsed
    if not args:
        nonce_m = re.search(r"with nonce\s+([A-Za-z0-9_-]+)", user_blob)
        if nonce_m:
            args = {"nonce": nonce_m.group(1)}
    return {"tool_calls": [{"name": probe_name, "arguments": args}]}


def last_user_text(payload: dict[str, Any]) -> str:
    """返回最后一段连续 user 消息的拼接文本，避免被尾部运行时上下文消息遮蔽。"""
    collected: list[str] = []
    for msg in reversed(payload.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            collected.append(_msg_content_to_text(msg.get("content")))
        elif collected:
            break
    collected.reverse()
    return "\n".join(collected)


def llm_diag(llm: G184MockLLMServer) -> str:
    calls = llm.snapshot_calls()
    rows = []
    for c in calls[-2:]:
        msgs = c.get("messages") or []
        roles = "".join(str(m.get("role"))[0] for m in msgs[-6:])
        last_u = last_user_text(c)[-50:]
        last_t = (latest_tool_result(c) or "")[:50]
        rows.append((c.get("index"), roles, last_u, last_t))
    return f"n={len(calls)} {rows}"


def latest_tool_result(payload: dict[str, Any]) -> str | None:
    """返回当前轮次紧邻尾部的 tool 返回内容（跳过尾部运行时附加的 user 提示消息）。"""
    for msg in reversed(payload.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "tool":
            return _msg_content_to_text(msg.get("content"))
        if role == "assistant":
            return None
    return None


def _default_llm_reply(payload: dict[str, Any], idx: int) -> dict[str, Any]:
    text = last_user_text(payload).strip()
    first_line = text.splitlines()[-1][:80] if text else f"call_{idx}"
    return {"content": f"MOCK_REPLY[{idx}]: {first_line}"}


_SITECUSTOMIZE_TEMPLATE = r'''
import json
import os
import threading
import time
from pathlib import Path

_API_ORIGIN = os.environ.get("G184_FAKE_FEISHU_ORIGIN", "").strip()
_INBOX_DIR = os.environ.get("G184_FAKE_FEISHU_INBOX", "").strip()
_DISPATCHED_DIR = os.environ.get("G184_FAKE_FEISHU_DISPATCHED", "").strip()
_ADAPTER_READY = os.environ.get("G184_ADAPTER_READY_FILE", "").strip()

if _API_ORIGIN:
    _API_BASE = f"{_API_ORIGIN}/open-apis"
    import agent_py_agent.agent.adapter.feishu as _feishu_mod
    import agent_py_agent.agent.adapter.feishu_card as _feishu_card_mod
    import agent_py_agent.agent.adapter.feishu_cloud as _feishu_cloud_mod
    import agent_py_agent.agent.adapter.feishu_profile as _feishu_profile_mod
    import agent_py_agent.agent.adapter.feishu_typing as _feishu_typing_mod

    _feishu_card_mod._API_BASE = _API_BASE
    _feishu_profile_mod._OPEN_BASE = {"feishu": _API_ORIGIN, "lark": _API_ORIGIN}
    _feishu_mod._FEIHSU_API_BASE = _API_BASE
    _feishu_typing_mod._FEISHU_API_BASE = _API_BASE
    _feishu_cloud_mod.API_BASE = _API_BASE

    if _INBOX_DIR:
        def _fake_start_long_connection(self) -> None:
            inbox = Path(_INBOX_DIR)
            dispatched = Path(_DISPATCHED_DIR)
            inbox.mkdir(parents=True, exist_ok=True)
            dispatched.mkdir(parents=True, exist_ok=True)

            def _poll() -> None:
                if _ADAPTER_READY:
                    p = Path(_ADAPTER_READY)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    tmp = p.with_suffix(".tmp")
                    tmp.write_text(str(os.getpid()), encoding="utf-8")
                    tmp.replace(p)
                while not self._stop_event.is_set():
                    try:
                        files = sorted(
                            f for f in inbox.iterdir()
                            if f.is_file() and f.suffix == ".json" and not f.name.startswith(".")
                        )
                    except OSError:
                        files = []
                    for fpath in files:
                        if self._stop_event.is_set():
                            return
                        try:
                            payload = json.loads(fpath.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        if isinstance(payload, dict) and "_g184_card_action" in payload:
                            self._handle_card_action(payload["_g184_card_action"])
                            try:
                                fpath.replace(dispatched / fpath.name)
                            except OSError:
                                pass
                            continue
                        disp = self._handle_feishu_event(payload)
                        if getattr(disp, "status", "") != "retryable":
                            try:
                                fpath.replace(dispatched / fpath.name)
                            except OSError:
                                pass
                        else:
                            break
                    self._stop_event.wait(0.02)

            self._ws_thread = threading.Thread(target=_poll, name="g184-feishu-inbox", daemon=True)
            self._ws_thread.start()

        _feishu_mod.FeishuAdapter._start_long_connection = _fake_start_long_connection
'''


@dataclass
class G184FeishuHarness:
    tmp_path: Path
    scenario: str
    mock_llm: G184MockLLMServer
    fake_feishu: G184FakeFeishuServer
    enable_tools: bool = True
    admin_enabled: bool = False
    progress_cards: bool = False
    extra_config: dict[str, Any] = field(default_factory=dict)
    port: int = field(default_factory=_free_port)
    gateway_proc: subprocess.Popen | None = None
    adapter_proc: subprocess.Popen | None = None
    _gw_log: Any = None
    _ad_log: Any = None
    gw_run_index: int = 0
    ad_run_index: int = 0
    event_seq: int = 0

    @property
    def agent_home(self) -> Path:
        return self.tmp_path / "owners" / "local" / "g184_home"

    @property
    def home_dir(self) -> Path:
        return self.tmp_path / "proc_home"

    @property
    def workspace_dir(self) -> Path:
        return self.tmp_path / "workspace"

    @property
    def inbox_dir(self) -> Path:
        return self.tmp_path / "fake_feishu" / "inbox"

    @property
    def dispatched_dir(self) -> Path:
        return self.tmp_path / "fake_feishu" / "dispatched"

    @property
    def config_path(self) -> Path:
        return self.tmp_path / "agent.yaml"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def prepare_config(self) -> None:
        self.agent_home.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.dispatched_dir.mkdir(parents=True, exist_ok=True)
        cfg_map: dict[str, Any] = {
            "gateway_port": self.port,
            "gateway_bind_host": "127.0.0.1",
            "my_agent_home": str(self.agent_home),
            "model_backend": "openai_compatible",
            "model_name": "g184-mock-model",
            "api_base": self.mock_llm.api_base,
            "api_key": "g184-test-key",
            "model_context_window_tokens": 96000,
            "enable_self_learning": False,
            "enable_plugins": False,
            "business_spaces_enabled": False,
            "enable_tools": self.enable_tools,
            "enable_decision_model": False,
            "home_context_enabled": False,
            "memory_curator_enabled": False,
            "gateway_per_user_owner_scoping": True,
            "gateway_user_inflight_limit": 2,
            "gateway_max_workers": 2,
            "gateway_http_max_request_workers": 32,
            "gateway_http_max_outstanding_requests": 64,
            "feishu_app_id": FEISHU_APP_ID,
            "feishu_app_secret": FEISHU_APP_SECRET,
            "feishu_connection_mode": "long_connection",
            "feishu_session_lock_enabled": False,
            "admin_channel_identity_enabled": self.admin_enabled,
            "im_progress_cards_enabled": self.progress_cards,
        }
        cfg_map.update(self.extra_config)
        cfg_lines = [
            f"{k}: {'true' if v else 'false'}" if isinstance(v, bool) else f"{k}: {v}"
            for k, v in cfg_map.items()
        ]
        self.config_path.write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")
        if self.admin_enabled:
            from agent_py_agent.agent.user_space.admin_password import admin_password_status

            if not admin_password_status(self.agent_home).get("configured"):
                set_admin_password(self.agent_home, ADMIN_PASS)

    def _site_dir(self, name: str) -> Path:
        d = self.tmp_path / f"_site_{name}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "sitecustomize.py").write_text(_SITECUSTOMIZE_TEMPLATE, encoding="utf-8")
        return d

    def _base_env(self, extra_py_paths: list[str] | None = None) -> dict[str, str]:
        repo_root = str(Path(agent_py_agent.__file__).resolve().parents[1])
        py_paths = [*(extra_py_paths or []), repo_root]
        existing_pp = os.environ.get("PYTHONPATH", "")
        if existing_pp:
            py_paths.append(existing_pp)
        env = {
            k: os.environ[k]
            for k in ("PATH", "LANG", "LC_ALL", "PYTHON_GIL", "PYTHONDONTWRITEBYTECODE")
            if k in os.environ
        }
        env["PYTHONPATH"] = os.pathsep.join(py_paths)
        env["HOME"] = str(self.home_dir)
        env["MY_AGENT_HOME"] = str(self.agent_home)
        env["MY_AGENT_CONFIG"] = str(self.config_path)
        env["XDG_CONFIG_HOME"] = str(self.home_dir / ".config")
        env["XDG_CACHE_HOME"] = str(self.home_dir / ".cache")
        env["XDG_STATE_HOME"] = str(self.home_dir / ".state")
        env["TMPDIR"] = str(self.tmp_path)
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["G184_FAKE_FEISHU_ORIGIN"] = self.fake_feishu.origin
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)
        return env

    def _python_cmd(self, *args: str) -> list[str]:
        gil = ("-X", "gil=0") if getattr(sys, "_is_gil_enabled", lambda: True)() is False else ()
        return [sys.executable, *gil, "-m", "agent_py_agent", "--config", str(self.config_path), *args]

    def start_gateway(self, *, configure_users: tuple[tuple[str, str], ...] = ((USER_A_ID, CHAT_A_ID),)) -> None:
        self.prepare_config()
        self.gw_run_index += 1
        site = self._site_dir(f"gw_{self.gw_run_index}")
        env = self._base_env(extra_py_paths=[str(site)])
        log_path = self.tmp_path / f"gateway_run_{self.gw_run_index}.log"
        self._gw_log = log_path.open("wb")
        self.gateway_proc = subprocess.Popen(
            self._python_cmd("gateway", "run"),
            cwd=self.workspace_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._gw_log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
        self._wait_gateway_ready()
        if self.gw_run_index == 1:
            for uid, cid in configure_users:
                self.configure_feishu_model(uid, cid)

    def _wait_gateway_ready(self, *, timeout: float = 180.0) -> None:
        assert self.gateway_proc is not None
        pid = self.gateway_proc.pid

        def _check() -> Any:
            assert self.gateway_proc is not None
            if self.gateway_proc.poll() is not None:
                log_path = self.tmp_path / f"gateway_run_{self.gw_run_index}.log"
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else ""
                raise AssertionError(f"Gateway 提前退出 (code={self.gateway_proc.returncode})\n{tail}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/status", timeout=1.0) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("status") == "running" and data.get("pid") == pid:
                            return data
            except OSError:
                return None
            return None

        try:
            wait_until(_check, timeout=timeout, desc=f"gateway pid={pid} running")
        except AssertionError as exc:
            log_path = self.tmp_path / f"gateway_run_{self.gw_run_index}.log"
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-180:] if log_path.exists() else ""
            raise AssertionError(f"{exc} | gw_log_tail={tail!r}") from exc

    def configure_feishu_model(self, user_id: str, conversation_id: str, chat_type: str = "") -> None:
        base_chat_id = conversation_id.split(":thread:", 1)[0]
        effective_chat_type = chat_type or ("group" if base_chat_id == GROUP_CHAT_ID else "p2p")
        profile_id = str(uuid.uuid4())
        headers = authenticated_headers(self.agent_home, user=user_id, channel="feishu")
        headers["Content-Type"] = "application/json"
        metadata: dict[str, Any] = {}
        if effective_chat_type == "group":
            metadata = {"channel_chat_type": "group", "channel_chat_id": base_chat_id}

        def _post(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{self.base_url}/client/models",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120.0) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, {"raw": exc.read().decode("utf-8", errors="replace")}

        add_body: dict[str, Any] = {
            "operation": "add",
            "conversation_id": conversation_id,
            "profile_id": profile_id,
            "profile": {
                "model_backend": "openai_compatible",
                "model_name": "g184-mock-model",
                "api_base": self.mock_llm.api_base,
                "api_key": "g184-test-key",
                "model_context_window_tokens": 96000,
            },
        }
        select_body: dict[str, Any] = {
            "operation": "select",
            "conversation_id": conversation_id,
            "profile_id": profile_id,
        }
        if metadata:
            add_body["metadata"] = metadata
            select_body["metadata"] = metadata

        st1, b1 = _post(add_body)
        assert st1 == 200 and b1.get("ok") is True, f"添加模型配置失败 ({user_id}, {conversation_id}): {st1} {b1}"
        st2, b2 = _post(select_body)
        assert st2 == 200 and b2.get("ok") is True, f"选择模型配置失败 ({user_id}, {conversation_id}): {st2} {b2}"

    def configure_local_admin_model(self) -> None:
        profile_id = str(uuid.uuid4())
        headers = authenticated_headers(self.agent_home)
        headers["Content-Type"] = "application/json"

        def _post(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{self.base_url}/client/models",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120.0) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, {"raw": exc.read().decode("utf-8", errors="replace")}

        st1, b1 = _post({
            "operation": "add",
            "conversation_id": "default",
            "profile_id": profile_id,
            "profile": {
                "model_backend": "openai_compatible",
                "model_name": "g184-mock-model",
                "api_base": self.mock_llm.api_base,
                "api_key": "g184-test-key",
                "model_context_window_tokens": 96000,
            },
        })
        assert st1 == 200 and b1.get("ok") is True, f"添加管理员模型配置失败: {st1} {b1}"
        st2, b2 = _post({
            "operation": "select",
            "conversation_id": "default",
            "profile_id": profile_id,
        })
        assert st2 == 200 and b2.get("ok") is True, f"选择管理员模型配置失败: {st2} {b2}"
        st3, b3 = _post({
            "operation": "set_default",
            "conversation_id": "default",
            "profile_id": profile_id,
        })
        assert st3 == 200 and b3.get("ok") is True, f"设置管理员默认模型失败: {st3} {b3}"

    def start_adapter(self) -> None:
        self.prepare_config()
        self.ad_run_index += 1
        site = self._site_dir(f"ad_{self.ad_run_index}")
        ready_file = self.tmp_path / f"adapter_ready_{self.ad_run_index}.pid"
        ready_file.unlink(missing_ok=True)
        env = self._base_env(extra_py_paths=[str(site)])
        env["G184_FAKE_FEISHU_INBOX"] = str(self.inbox_dir)
        env["G184_FAKE_FEISHU_DISPATCHED"] = str(self.dispatched_dir)
        env["G184_ADAPTER_READY_FILE"] = str(ready_file)
        log_path = self.tmp_path / f"adapter_run_{self.ad_run_index}.log"
        self._ad_log = log_path.open("wb")
        self.adapter_proc = subprocess.Popen(
            self._python_cmd("adapter", "start", "--channel", "feishu"),
            cwd=self.workspace_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._ad_log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )

        def _ready() -> bool:
            assert self.adapter_proc is not None
            if self.adapter_proc.poll() is not None:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:] if log_path.exists() else ""
                raise AssertionError(f"Adapter 提前退出 (code={self.adapter_proc.returncode})\n{tail}")
            return ready_file.is_file() and ready_file.stat().st_size > 0

        wait_until(_ready, timeout=60.0, desc=f"adapter run {self.ad_run_index} ready")

    def stop_gateway(self) -> None:
        if self.gateway_proc is not None:
            pid = self.gateway_proc.pid
            if self.gateway_proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    self.gateway_proc.send_signal(signal.SIGTERM)
                try:
                    self.gateway_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(pid, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self.gateway_proc.wait(timeout=15)
            self.gateway_proc = None
        if self._gw_log is not None:
            self._gw_log.close()
            self._gw_log = None

    def stop_all(self) -> None:
        for proc_attr, log_attr in (("adapter_proc", "_ad_log"), ("gateway_proc", "_gw_log")):
            proc = getattr(self, proc_attr)
            if proc is not None:
                pid = proc.pid
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.send_signal(signal.SIGTERM)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(pid, signal.SIGKILL)
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=15)
                setattr(self, proc_attr, None)
            log_handle = getattr(self, log_attr)
            if log_handle is not None:
                log_handle.close()
                setattr(self, log_attr, None)

    def push_feishu_event(
        self,
        *,
        text: str = "",
        user_id: str = USER_A_ID,
        chat_id: str = CHAT_A_ID,
        chat_type: str = "p2p",
        message_id: str | None = None,
        event_id: str | None = None,
        msg_type: str = "text",
        content_dict: dict[str, Any] | None = None,
        mention_bot: bool = False,
        parent_id: str = "",
        root_id: str = "",
        thread_id: str = "",
    ) -> str:
        self.event_seq += 1
        seq = self.event_seq
        mid = message_id or f"om_{self.scenario}_{seq:03d}"
        eid = event_id or f"ev_{self.scenario}_{seq:03d}"
        mentions: list[dict[str, Any]] = []
        final_text = text
        if mention_bot:
            if "@_user_1" not in final_text:
                final_text = f"@_user_1 {final_text}".strip()
            mentions.append({
                "key": "@_user_1",
                "id": {"open_id": BOT_OPEN_ID},
                "name": "G184Bot",
            })
        if content_dict is not None:
            content_str = json.dumps(content_dict, ensure_ascii=False)
        else:
            content_str = json.dumps({"text": final_text}, ensure_ascii=False)
        msg_obj: dict[str, Any] = {
            "message_id": mid,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "message_type": msg_type,
            "content": content_str,
            "create_time": str(int(time.time() * 1000)),
        }
        if mentions:
            msg_obj["mentions"] = mentions
        if parent_id:
            msg_obj["parent_id"] = parent_id
        if root_id:
            msg_obj["root_id"] = root_id
        if thread_id:
            msg_obj["thread_id"] = thread_id
        payload = {
            "schema": "2.0",
            "header": {
                "event_id": eid,
                "event_type": "im.message.receive_v1",
                "create_time": str(int(time.time() * 1000)),
                "app_id": FEISHU_APP_ID,
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": user_id},
                    "sender_type": "user",
                },
                "message": msg_obj,
            },
        }
        target = self.inbox_dir / f"{seq:04d}_{eid}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return mid

    # 函数用途: 另起一段对话。上一个用例的那一轮可能还在收尾，这时会被拒绝；等它结束再来，真的换了会话才往下走。
    def start_new_session(self, *, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            mid = self.push_feishu_event(text="/new")
            reply = self.fake_feishu.wait_for_reply_to(mid, timeout=timeout)[0]
            if "已在当前目录启用" in str(reply.get("text")):
                break
            assert time.monotonic() < deadline, f"一直没能另起一段对话: {reply.get('text')}"
            time.sleep(0.2)
        self.fake_feishu.reset_events()
        self.mock_llm.reset_calls()

    def push_card_action(
        self,
        *,
        operator_open_id: str,
        message_id: str,
        chat_id: str,
        value: dict[str, Any],
    ) -> None:
        self.event_seq += 1
        seq = self.event_seq
        payload = {
            "_g184_card_action": {
                "operator_open_id": operator_open_id,
                "message_id": message_id,
                "chat_id": chat_id,
                "value": value,
            }
        }
        target = self.inbox_dir / f"{seq:04d}_card_{seq:03d}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)


_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
_HEX_ID_RE = re.compile(r"\b(?:req|ses|job|run|tsk|act|sub|call|ing|msg|om_out|rx|file_key|img_key)_[A-Za-z0-9_-]{4,}\b")
_PORT_RE = re.compile(r"127\.0\.0\.1:\d+")


def normalize_text(text: str, *, home_dir: Path | None = None) -> str:
    s = str(text)
    if home_dir is not None:
        s = s.replace(str(home_dir), "<TMP>")
        s = s.replace(str(home_dir.resolve()), "<TMP>")
    s = _PORT_RE.sub("127.0.0.1:<PORT>", s)
    s = _UUID_RE.sub("<UUID>", s)
    s = _ISO_TS_RE.sub("<TS>", s)
    s = _HEX_ID_RE.sub(lambda m: f"<{m.group(0).split('_')[0].upper()}_ID>", s)
    return s


def normalize_structure(obj: Any, *, home_dir: Path | None = None) -> Any:
    if isinstance(obj, str):
        return normalize_text(obj, home_dir=home_dir)
    if isinstance(obj, list):
        return [normalize_structure(x, home_dir=home_dir) for x in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in ("at", "seq", "create_time", "timestamp", "pid"):
                continue
            out[k] = normalize_structure(v, home_dir=home_dir)
        return out
    return obj




def summarize_model_calls(calls: list[dict[str, Any]], *, home_dir: Path) -> list[dict[str, Any]]:
    """提取模型可见请求的关键结构（去掉挥发字段并保留消息角色与文本/媒体块）。"""
    out: list[dict[str, Any]] = []
    for c in calls:
        msgs: list[dict[str, Any]] = []
        for m in c.get("messages") or []:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            content = m.get("content")
            if role == "system":
                msgs.append({"role": "system", "has_content": bool(content), "len_bucket": len(str(content or "")) // 500})
            elif isinstance(content, list):
                parts = []
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    ptype = p.get("type")
                    if ptype == "text":
                        parts.append({"type": "text", "text": normalize_text(str(p.get("text") or ""), home_dir=home_dir)})
                    elif ptype == "image_url":
                        url = str((p.get("image_url") or {}).get("url") or "")
                        parts.append({"type": "image_url", "prefix": url[:32], "len": len(url)})
                    else:
                        parts.append({"type": str(ptype)})
                msgs.append({"role": role, "content_parts": parts})
            else:
                msgs.append({"role": role, "content": normalize_text(str(content or ""), home_dir=home_dir)})
        out.append({
            "index": c.get("index"),
            "stream": c.get("stream"),
            "tool_count": len(c.get("tool_names") or []),
            "messages": msgs,
        })
    return out
