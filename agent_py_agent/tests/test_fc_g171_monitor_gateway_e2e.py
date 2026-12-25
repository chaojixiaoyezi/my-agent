"""真实网关进程端到端：3 个用户各配 60 秒提醒监控，中途重启网关 1 次，实测间隔 <= 61s、不漏不重。

覆盖 Part B：不连外网、不开沙盒（本地 127.0.0.1 回环假模型），总耗时控制在 6 分钟内。
"""
from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space import kept_files

pytestmark = pytest.mark.slow  # 真网关跑满四轮，三分半钟
_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROFILE_ID = "7a1d5b9c-4e20-4c6a-9f81-171000000001"
_PROBE_TOOL_NAME = "my_agent_capability_probe"
_USERS = (
    ("local", "main", "main"),
    ("feishu", "user", "ou_g171_live_u1"),
    ("feishu", "user", "ou_g171_live_u2"),
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _status_ready(port: int) -> bool:
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        conn.request("GET", "/status")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            conn.close()


@contextmanager
def _local_fake_model_server():
    """本机 127.0.0.1 回环假 OpenAI 兼容端点，正确应答能力探针与提醒轮次，零外网、零沙盒。"""

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(raw.decode("utf-8"))
            rows = [row.get("function", row) for row in req.get("tools", [])]
            tool_names = [row.get("name", "") for row in rows]
            if tool_names == [_PROBE_TOOL_NAME]:
                descriptor = rows[0].get("parameters") or rows[0].get("input_schema") or {}
                wire = json.dumps(req.get("messages", []), ensure_ascii=False)
                name, nonce = re.findall(r"Call (\w+) exactly once with nonce ([0-9a-f]+)", wire)[-1]
                args: dict[str, object] = {"nonce": nonce}
                if name == _PROBE_TOOL_NAME and "detail" in (descriptor.get("properties") or {}):
                    asked = json.loads(
                        re.findall(
                            r"Pass these exact arguments: (\{.*?\})\. Do not answer",
                            wire.replace('\\"', '"'),
                        )[-1]
                    )
                    args = asked
                message: dict[str, object] = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "toolu_probe_g171",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
                finish_reason = "tool_calls"
            else:
                message = {"role": "assistant", "content": "例行心跳提醒已确认。"}
                finish_reason = "stop"
            payload = {
                "id": "chatcmpl-g171",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "g171-fake",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {"prompt_tokens": 8, "completion_tokens": 8, "total_tokens": 16},
            }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join(timeout=5.0)


class _GatewayChild:
    """管理真实 `agent_py_agent gateway run` 子进程的启动、就绪探测与优雅退出。"""

    def __init__(self, root: Path, config_path: Path, home: Path, port: int) -> None:
        self.root = root
        self.config_path = config_path
        self.home = home
        self.port = port
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = root / "gateway-live.log"
        self._log_file = None

    def start(self, *, timeout: float = 60.0) -> float:
        if self.proc is not None and self.proc.poll() is None:
            raise RuntimeError("gateway child already running")
        env = {
            **os.environ,
            "HOME": str(self.home),
            "MY_AGENT_HOME": str(self.home),
            "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT.parent), str(_REPO_ROOT)]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.pop("MY_AGENT_HOSTING_GATEWAY_PID", None)
        self._log_file = self.log_path.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agent_py_agent", "--config", str(self.config_path), "gateway", "run"],
            cwd=self.root,
            env=env,
            stdout=self._log_file,
            stderr=self._log_file,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                raise AssertionError(f"gateway exited early rc={self.proc.returncode}:\n{tail}")
            if _status_ready(self.port):
                return time.time()
            time.sleep(0.25)
        tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
        raise AssertionError(f"gateway failed to become ready within {timeout}s:\n{tail}")

    def stop(self, *, timeout: float = 25.0) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self.proc.wait(timeout=10.0)
            self.proc = None
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None


def _seed_user_monitor(
    tmp_path: Path,
    home: Path,
    provider: str,
    kind: str,
    owner_id: str,
    *,
    anchor_at: float,
    endpoint: str,
) -> dict[str, object]:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(home),
            my_agent_owner_provider=provider,
            my_agent_owner_kind=kind,
            my_agent_owner_id=owner_id,
            enable_plugins=False,
            home_context_enabled=False,
            memory_curator_enabled=False,
            enable_subagents=False,
            stream_enabled=False,
        ),
        tmp_path,
    )
    if provider == "local":
        assert execute_model_profile_operation(
            agent,
            "add",
            {
                "profile_id": _PROFILE_ID,
                "profile": {
                    "model_backend": "openai_compatible",
                    "model_name": "g171-fake",
                    "api_base": endpoint,
                    "api_key": "synthetic-g171-key",
                    "model_context_window_tokens": 128000,
                },
            },
        )["ok"]
        assert execute_model_profile_operation(agent, "set_default", {"profile_id": _PROFILE_ID})["ok"]
        assert execute_model_profile_operation(
            agent, "set_shared", {"profile_id": _PROFILE_ID, "enabled": True}
        )["ok"]
        assert execute_model_profile_operation(
            agent, "set_initial", {"profile_id": _PROFILE_ID}
        )["ok"]
    owner_home = agent.home_paths.owner_home_dir
    sched_root = agent.scheduler_repository.root
    owner_dict = dict(agent.scheduler_repository.owner)
    due_owner_dict = dict(agent.scheduler_repository.due_owner)
    thread = agent.conversation_store.threads.get_or_create(
        {
            "channel": "feishu" if provider == "feishu" else "tui",
            "channel_conversation_id": f"oc_g171_live_{owner_id}",
            "channel_user_id": owner_id,
            "canonical_user_id": owner_id,
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(owner_home),
        }
    )
    job, _ = agent.scheduler_repository.create_job(
        SchedulerJobCreateRequest(
            name=f"实测60秒提醒-{owner_id}",
            prompt="例行心跳提醒",
            thread_id=thread.thread_id,
            schedule={
                "kind": "every",
                "every_seconds": 60,
                "timezone": "UTC",
                "anchor_at": anchor_at,
            },
            creator={"local": True} if provider == "local" else {"channel": "feishu", "actor_id": owner_id},
            now=time.time(),
        )
    )
    kept_files.close_connections(owner_home, scope="user")
    return {
        "label": f"{provider}/{kind}/{owner_id}",
        "owner_home": owner_home,
        "sched_root": sched_root,
        "owner": owner_dict,
        "due_owner": due_owner_dict,
        "job_id": str(job["job_id"]),
    }


def _read_finished_runs(entry: dict[str, object]) -> list[dict[str, object]]:
    """直接只读解析 history.jsonl，避免测试轮询与真实网关进程争抢 SQLite 锁。"""
    history_path = Path(entry["sched_root"]) / "history.jsonl"
    if not history_path.is_file():
        return []
    job_id = str(entry["job_id"])
    rows: list[dict[str, object]] = []
    for line in history_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("job_id") == job_id:
            rows.append(row)
    rows.sort(key=lambda r: float(r.get("scheduled_for") or 0.0))
    return rows


def _run_timestamp(run: dict[str, object]) -> float:
    for field in ("started_at", "claimed_at", "created_at", "ended_at"):
        val = run.get(field)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    return float(run.get("scheduled_for") or 0.0)


def test_b_real_gateway_three_users_with_midway_restart(tmp_path):
    """Part B：真实 gateway 进程 + 3 用户各 60 秒提醒监控 + 中途重启 1 次，间隔 <= 61s、不漏不重。"""
    test_started = time.monotonic()
    home = tmp_path / "home"
    workspace = home / "owners" / "local" / "main" / "tasks" / "g171"
    workspace.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    config = {
        "my_agent_home": str(home),
        "workspace_root": str(workspace),
        "gateway_port": port,
        "gateway_bind_host": "127.0.0.1",
        "model_backend": "echo",
        "stream_enabled": False,
        "enable_plugins": False,
        "home_context_enabled": False,
        "memory_curator_enabled": False,
        "business_spaces_enabled": False,
        "enable_subagents": False,
    }
    config_path = tmp_path / "agent_config.yaml"
    config_path.write_text(
        "\n".join(f"{k}: {json.dumps(v)}" for k, v in config.items()) + "\n",
        encoding="utf-8",
    )

    with _local_fake_model_server() as endpoint:
        # anchor 设为当前时间前 42 秒，使第一轮约在网关就绪后 ~18 秒内触发，4 轮总耗时约 3.5 分钟（< 6 分钟上限）
        anchor_at = time.time() - 42.0
        entries = [
            _seed_user_monitor(tmp_path, home, prov, kind, uid, anchor_at=anchor_at, endpoint=endpoint)
            for prov, kind, uid in _USERS
        ]
        kept_files.close_connections(home / "gateway", scope="gateway")

        child = _GatewayChild(tmp_path, config_path, home, port)
        try:
            child.start(timeout=60.0)

            # 阶段 1：等待 3 个用户各自完成至少 2 轮（产生 1 个重启前的真实相邻间隔）
            phase1_deadline = time.monotonic() + 135.0
            while time.monotonic() < phase1_deadline:
                counts = [len(_read_finished_runs(e)) for e in entries]
                if all(c >= 2 for c in counts):
                    break
                time.sleep(1.0)
            else:
                now_wall = time.time()
                details = []
                for e in entries:
                    runs = _read_finished_runs(e)
                    st = [f"{r.get('status')}:{r.get('error_code') or ''}" for r in runs]
                    owner = e["owner"]
                    due_owner = e["due_owner"]
                    repo = SchedulerRepository(
                        e["sched_root"],
                        owner_provider=str(owner["provider"]),
                        owner_kind=str(owner["kind"]),
                        owner_id=str(owner["id"]),
                        due_owner_id=str(due_owner["id"]),
                    )
                    try:
                        job = repo.get_job(str(e["job_id"])) or {}
                    finally:
                        kept_files.close_connections(e["owner_home"], scope="user")
                    nxt = job.get("next_run_at")
                    nxt_d = round(float(nxt) - now_wall, 1) if isinstance(nxt, (int, float)) else None
                    details.append(
                        f"{e['label']}:n={len(runs)},st={st},jst={job.get('status')},pr={job.get('paused_reason')},nxt={nxt_d}"
                    )
                raw_lines = [
                    ln.strip()
                    for ln in child.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if ln.strip() and "[gateway-connection-budget]" not in ln
                ]
                raise AssertionError(
                    "P1_STATS " + "; ".join(details) + "\n"
                    + "P1_TAIL " + " | ".join(ln[-120:] for ln in raw_lines[-4:])
                )

            # 阶段 2：中途重启真实 gateway 进程 1 次
            restart_started_wall = time.time()
            child.stop(timeout=25.0)
            restart_ready_wall = child.start(timeout=60.0)

            # 阶段 3：等待 3 个用户各自完成至少 4 轮（重启后再跑 2 轮，产生重启后的真实相邻间隔）
            phase3_deadline = min(test_started + 340.0, time.monotonic() + 170.0)
            while time.monotonic() < phase3_deadline:
                counts = [len(_read_finished_runs(e)) for e in entries]
                if all(c >= 4 for c in counts):
                    break
                time.sleep(1.0)
            else:
                counts = [len(_read_finished_runs(e)) for e in entries]
                raw_lines = [
                    ln.strip()
                    for ln in child.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if ln.strip() and "[gateway-connection-budget]" not in ln
                ][-4:]
                raise AssertionError(f"G171_B_PHASE3_TIMEOUT counts={counts} log={' | '.join(raw_lines)}")
        finally:
            child.stop(timeout=25.0)

    elapsed = time.monotonic() - test_started
    assert elapsed <= 360.0, f"Part B exceeded 6 minute budget: {elapsed:.1f}s"

    # 逐用户核对不漏、不重、重启窗口外相邻实测间隔 <= 61s
    violations: list[str] = []
    summaries: list[str] = []
    for entry in entries:
        runs = _read_finished_runs(entry)
        run_ids = [str(r["run_id"]) for r in runs]
        scheduled = [float(r["scheduled_for"]) for r in runs]
        actuals = [_run_timestamp(r) for r in runs]
        lateness_list = [max(0.0, a - s) for a, s in zip(actuals, scheduled)]

        assert len(runs) >= 4, f"{entry['label']}: expected >=4 runs, got {len(runs)}"
        statuses = [str(r.get("status") or "") for r in runs]
        assert all(s == "done" for s in statuses), f"{entry['label']}: non-done statuses={statuses}"
        assert len(set(run_ids)) == len(run_ids), f"{entry['label']}: duplicate run_ids {run_ids}"
        assert len({round(s, 3) for s in scheduled}) == len(scheduled), (
            f"{entry['label']}: duplicate scheduled_for {scheduled}"
        )

        # 检查是否漏跑：相邻 scheduled_for 差值必须都是 60 秒
        sched_gaps = [scheduled[i] - scheduled[i - 1] for i in range(1, len(scheduled))]
        assert all(abs(g - 60.0) <= 0.5 for g in sched_gaps), (
            f"{entry['label']}: missed or irregular scheduled_for gaps={sched_gaps}"
        )

        # 计算重启窗口外的真实间隔
        outside_intervals: list[float] = []
        for i in range(1, len(actuals)):
            prev_t, curr_t = actuals[i - 1], actuals[i]
            straddles_restart = prev_t <= restart_ready_wall and curr_t >= restart_started_wall
            if not straddles_restart:
                outside_intervals.append(curr_t - prev_t)

        assert outside_intervals, f"{entry['label']}: no non-restart intervals measured"
        max_interval = max(outside_intervals)
        max_late = max(lateness_list)
        summary = (
            f"{entry['label']}: runs={len(runs)} "
            f"outside_intervals={[round(x, 2) for x in outside_intervals]} "
            f"max_interval={max_interval:.2f}s max_lateness={max_late:.2f}s"
        )
        summaries.append(summary)
        print(f"[G171-B] {summary} elapsed={elapsed:.1f}s")
        if max_interval > 61.0:
            violations.append(
                f"{entry['label']}: max interval outside restart {max_interval:.2f}s > 61.0s "
                f"(intervals={[round(x, 2) for x in outside_intervals]}, max_lateness={max_late:.2f}s)"
            )

    assert not violations, " | ".join(violations) + " || ALL: " + "; ".join(summaries)
