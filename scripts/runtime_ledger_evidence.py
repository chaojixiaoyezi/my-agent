"""验收脚本共用的 Gateway 请求、入口账本定位与运行证据查询。"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

from agent_py_agent.cli.gateway_client_headers import gateway_script_headers

CLI_CHANNEL = "chat"
RUNNING_STATUSES = frozenset({"EXECUTING", "STARTED", "PENDING"})


def runs_since(conn: sqlite3.Connection, since: float) -> list[dict]:
    rows = conn.execute(
        "SELECT agent_run_id, task_run_id, parent_agent_run_id, delegation_id, role, status, created_at "
        "FROM agent_runs WHERE created_at >= ? ORDER BY created_at",
        (since,),
    ).fetchall()
    return [
        {
            "agent_run_id": r[0],
            "task_run_id": r[1],
            "parent_agent_run_id": r[2],
            "delegation_id": r[3],
            "role": r[4],
            "status": r[5],
            "created_at": r[6],
        }
        for r in rows
    ]


def tool_operations(conn: sqlite3.Connection, run_ids: list[str]) -> list[dict]:
    if not run_ids:
        return []
    marks = ",".join("?" * len(run_ids))
    rows = conn.execute(
        f"SELECT operation_id, agent_run_id, attempt_id, operation_type, canonical_scope, status, "
        f"outcome_json, created_at FROM tool_operations WHERE agent_run_id IN ({marks}) "
        f"ORDER BY created_at",
        run_ids,
    ).fetchall()
    out = []
    for r in rows:
        op = {
            "operation_id": r[0],
            "agent_run_id": r[1],
            "attempt_id": r[2],
            "operation_type": r[3],
            "canonical_scope": r[4],
            "status": r[5],
            "outcome_json": r[6],
            "created_at": r[7],
        }
        try:
            op["outcome"] = json.loads(op["outcome_json"] or "{}")
        except json.JSONDecodeError:
            op["outcome"] = {"_parse_error": True}
        out.append(op)
    return out


def completed_run_events(conn: sqlite3.Connection, runs: list[dict]) -> dict:
    """按运行 ID 收集完成事件，各运行内按序号排列。"""
    result = {}
    for run in runs:
        rows = conn.execute(
            "SELECT event_type, payload_json FROM runtime_events "
            "WHERE agent_run_id = ? AND event_type = 'agent_run.completed' ORDER BY seq",
            (run["agent_run_id"],),
        ).fetchall()
        result[run["agent_run_id"]] = [
            {"event_type": r[0], "payload_json": r[1]} for r in rows
        ]
    return result


# 调用方提供的部署凭据优先，读取失败不得进入网络请求。
def _http(method: str, url: str, payload: dict | None = None,
          headers: dict | None = None) -> dict:
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if not req.has_header("X-gateway-token"):
        for key, value in gateway_script_headers().items():
            req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if not body:
                return {"http_status": resp.status, "raw": ""}
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                return {"http_status": resp.status, "raw": body}
            if isinstance(parsed, dict):
                parsed["http_status"] = resp.status
                return parsed
            return {"http_status": resp.status, "raw": body}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                parsed["http_status"] = exc.code
                return parsed
        except json.JSONDecodeError:
            pass
        return {"http_status": exc.code, "raw": body, "error": body[:200]}
    except (urllib.error.URLError, OSError) as exc:
        return {"http_status": 0, "error": f"connection_error: {exc}"}


def ask(gateway: str, goal: str, *, user_id: str, channel: str,
         conversation_id: str = "") -> dict:
    payload = {"kind": "ask", "goal": goal}
    if conversation_id:
        payload["conversation_id"] = conversation_id
    headers = {}
    if user_id:
        headers["X-User-Id"] = user_id
    if channel:
        headers["X-Channel"] = channel
    return _http("POST", f"{gateway}/ask", payload, headers)


def result(gateway: str, request_id: str, *, user_id: str = "",
            channel: str = "") -> dict:
    headers = {}
    if user_id:
        headers["X-User-Id"] = user_id
    if channel:
        headers["X-Channel"] = channel
    return _http("GET", f"{gateway}/result/{request_id}", headers=headers)


# 同一渠道内查找用户库，缺失时不能跨渠道误读本地账本。
def owner_db_path(owners_root: str, *, user_id: str = "",
                   channel: str = "") -> Path | None:
    base = Path(owners_root)
    if user_id and channel and channel != CLI_CHANNEL:
        scoped = base / "providers" / channel / "users" / user_id / "runtime.db"
        if scoped.is_file():
            return scoped
        wild = sorted((base / "providers" / channel / "users").glob("*/runtime.db"))
        if wild:
            return wild[0]
        return None
    candidates = sorted(base.glob("local/*/runtime.db")) or sorted(base.glob("*/runtime.db"))
    return candidates[0] if candidates else None


def ledger(owners_root: str, *, user_id: str = "", channel: str = "") -> sqlite3.Connection:
    path = owner_db_path(owners_root, user_id=user_id, channel=channel)
    if path is None:
        raise FileNotFoundError(
            f"no runtime.db for user_id={user_id!r} channel={channel!r} under {owners_root}"
        )
    return sqlite3.connect(str(path), timeout=15)


def attempts_settled(conn: sqlite3.Connection, runs: list[dict]) -> dict:
    result = {}
    for run in runs:
        rows = conn.execute(
            "SELECT attempt_id, status, ended_at FROM agent_attempts WHERE agent_run_id = ?",
            (run["agent_run_id"],),
        ).fetchall()
        result[run["agent_run_id"]] = [
            {"attempt_id": r[0], "status": r[1], "ended_at": r[2]} for r in rows
        ]
    return result


def wait_op_running(conn: sqlite3.Connection, since: float, *,
                     operation_type: str = "run_command", timeout: float = 120.0,
                     interval: float = 1.0) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = runs_since(conn, since)
        for op in tool_operations(conn, [r["agent_run_id"] for r in runs]):
            if (op.get("operation_type") or "") != operation_type:
                continue
            if op["status"] in RUNNING_STATUSES:
                return op
        time.sleep(interval)
    return None
