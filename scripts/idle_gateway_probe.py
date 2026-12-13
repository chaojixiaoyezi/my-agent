#!/usr/bin/env python3
"""只量本脚本拉起的前台 echo Gateway；端口 0 关闭 HTTP，就绪凭本次运行的状态文件。

在仓库根目录运行，例如（目录必须全新；换名可保留另一份样本）：
python -m scripts.idle_gateway_probe --home /private/tmp/idle-synthetic-example --owners 200 \
    --seconds 20 -- python -m agent_py_agent gateway run

Linux 用 /tmp。只允许新建合成家目录，拒绝既有目录、生产副本、任意命令和附加参数。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


def build_synthetic_home(root: Path, size: int):
    """测试与独立探针共用布局。每人一个完成回合、两个远期计划；不构建模型或适配器。"""
    from agent_py_agent.agent.gateway_parts import recovery
    from agent_py_agent.agent.gateway_parts.inbox_fairness import gateway_inbox_owner
    from agent_py_agent.agent.gateway_parts.io import (
        gateway_turn_transition,
        new_gateway_request_id,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.scheduler import (
        SchedulerDueIndex,
        SchedulerJobCreateRequest,
        SchedulerRepository,
    )
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    if size not in (20, 200):
        raise ValueError("owners 必须是 20 或 200")
    root.mkdir(mode=0o700, exist_ok=False)
    home = ensure_my_agent_home(root)
    paths = gateway_paths_from_root(home.owner_workspace_dir / "runtime" / "services" / "gateway")
    ensure_gateway_folders(paths)
    due = SchedulerDueIndex(home.global_index_dir / "scheduler_due.sqlite3")
    owners = {}
    now = time.time()
    for i in range(size):
        identity = OwnerIdentity.local_main() if not i else OwnerIdentity.provider_user("feishu", f"idle-{i:03}")
        # 用正式布局，只物化本测试需要的账本；不为每人写不相关的人设、技能和记忆模板。
        owner = resolve_owner_home(root, identity)
        repository = SchedulerRepository(
            owner.scheduler_dir, owner_provider=identity.provider, owner_kind=identity.owner_kind,
            owner_id=owner.owner_id, due_owner_id=identity.owner_id, due_index=due,
        )
        for days in (30, 60):
            run_at = datetime.fromtimestamp(now + days * 86400, timezone.utc).isoformat()
            job, reused = repository.create_job(SchedulerJobCreateRequest(
                name=f"idle-{days}", prompt="synthetic", thread_id=f"thread-{i}",
                schedule={"kind": "at", "at": run_at, "timezone": "UTC"}, now=now,
            ))
            if reused or job["status"] != "active" or job["next_run_at"] <= now:
                raise RuntimeError("合成计划未按预期登记为远期任务")
        user = identity.owner_id if i else "local-agent"
        # 直接从历史请求构建终态，不重放前台 admission 和模型执行。归档、历史与完成证明都用产品写口。
        request_id = new_gateway_request_id()
        request = {
            "id": request_id, "kind": "ask", "prompt": "synthetic", "user_id": user, "save": False,
            "source": "chat", "created_at": now, "attempts": 1,
            "conversation": {"channel": identity.provider, "channel_user_id": user,
                             "canonical_user_id": user, "channel_conversation_id": f"session-{i}"},
            "metadata": {"channel": identity.provider, "channel_chat_type": "p2p" if i else ""},
        }
        if gateway_inbox_owner(request) != (identity.provider, identity.owner_kind, identity.owner_id):
            raise RuntimeError("合成请求归属与调度账本不符")
        response = {"id": request_id, "status": "done", "ok": True}
        payload = recovery._terminal_gateway_request_payload(request_id, request, response)
        with gateway_turn_transition(paths, request_id):
            recovery._commit_gateway_terminal_request(
                paths, paths.processing / f"{request_id}.json", paths.done, request_id, payload,
            )
        recovery._project_recovered_terminal_response(paths, request_id, settlement_ok=True)
        owners[identity] = repository
    if len(due.snapshot()) != size:
        raise RuntimeError("远期计划的 owner 数量与合成规模不符")
    return SimpleNamespace(home=home, paths=paths, owners=owners)


class _ProbeError(Exception):
    """只接收静态错误码；禁止传入子进程输出或原始参数。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _ProbeError("invalid_arguments")


class _SlowLines:
    """只存计数；跨块半行有界，排除就绪前开始和窗口末尾未完成的行。"""

    def __init__(self):
        self.tail = b""
        self.skip = False
        self.count = 0

    def feed(self, chunk: bytes, *, measuring: bool):
        for block in chunk.splitlines(keepends=True):
            complete = block.endswith(b"\n")
            if not self.skip:
                self.tail += block
                if len(self.tail) > 65536:
                    raise _ProbeError("log_line_too_long")
                if measuring and complete and re.search(rb"\bGATEWAY_[A-Z0-9_]+_SLOW\b", self.tail):
                    self.count += 1
            if complete:
                self.tail = b""
                self.skip = False
            elif not measuring:
                self.skip = True
                self.tail = b""


def _sample(pid):
    # 子进程仍由 Popen 持有；采样期间不回收，避免 PID 复用。
    if sys.platform == "darwin":
        # rusage_info_v0: UUID 后依次是 user/system(ns)、两种唤醒、pageins、wired、RSS、phys_footprint、起止时间。
        class Usage(ctypes.Structure):
            _fields_ = [("uuid", ctypes.c_ubyte * 16), ("fields", ctypes.c_uint64 * 10)]

        usage = Usage()
        read = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage
        read.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        if read(pid, 0, ctypes.byref(usage)):
            raise _ProbeError("measurement_failed")
        fields = usage.fields
        return (fields[0] + fields[1]) / 1e9, fields[7], "phys_footprint"
    # Linux stat 的 comm 允许空格和括号，尾部从第 3 字段开始。RSS 不是 macOS 足迹。
    fields = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
    cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    return cpu, int(fields[21]) * os.sysconf("SC_PAGE_SIZE"), "rss"


def _ready(state, pid, workspace):
    return (
        isinstance(state, dict) and state.get("status") == "running" and state.get("pid") == pid
        and type(state.get("http_port")) is int and state["http_port"] == 0 and state.get("http_bind_host") == "127.0.0.1"
        and state.get("gateway_workspace") == str(workspace)
        and state.get("model_name") == "echo" and not state.get("processing_recovery_pending")
    )


def _measure(child, paths, seconds):
    stream = child.stdout.fileno()
    os.set_blocking(stream, False)
    lines = _SlowLines()

    def drain(measuring):
        if child.poll() is not None:
            raise _ProbeError("gateway_exited")
        for _ in range(32):
            try:
                chunk = os.read(stream, 65536)
            except BlockingIOError:
                return
            if not chunk:
                raise _ProbeError("gateway_log_closed")
            lines.feed(chunk, measuring=measuring)
        raise _ProbeError("log_budget_exceeded")

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        drain(False)
        try:
            with paths.state.open("rb") as handle:
                state = json.loads(handle.read(262145))
        except (FileNotFoundError, json.JSONDecodeError):
            state = None
        if _ready(state, child.pid, paths.root):
            break
        time.sleep(0.05)
    else:
        raise _ProbeError("gateway_not_ready")

    drain(False)
    start_cpu, first, kind = _sample(child.pid)
    start = time.monotonic()
    peak = first
    while True:
        remaining = start + seconds - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining, 0.1))
        drain(True)
        cpu, last, _ = _sample(child.pid)
        elapsed = time.monotonic() - start
        peak = max(peak, last)
        if elapsed >= seconds:
            break
    if child.poll() is not None or cpu < start_cpu:
        raise _ProbeError("gateway_not_continuous")
    return {
        "elapsed_s": elapsed, "cpu_s": cpu - start_cpu, "cpu_cores": (cpu - start_cpu) / elapsed,
        "memory_kind": kind, "first_bytes": first, "last_bytes": last, "peak_sampled_bytes": peak,
        "slow_lines": lines.count,
    }


def _validate(home, command, seconds):
    if sys.platform not in ("darwin", "linux"):
        raise _ProbeError("unsupported_platform")
    if not 1 <= seconds <= 120:
        raise _ProbeError("invalid_duration")
    if command[:1] == ["--"]:
        command = command[1:]
    if not command or command[0] not in ("python", "python3", sys.executable) or command[1:] != [
        "-m", "agent_py_agent", "gateway", "run",
    ]:
        raise _ProbeError("expected_foreground_gateway_command")
    parent = Path("/private/tmp" if sys.platform == "darwin" else "/tmp")
    if home.parent != parent or not re.fullmatch(r"idle-synthetic-[A-Za-z0-9_-]{1,64}", home.name):
        raise _ProbeError("expected_fresh_idle_synthetic_home")


def _probe(args):
    _validate(args.home, args.command, args.seconds)
    # 排他新建私有根，子进程不继承调用者的配置、凭据、代理或待测路径。
    root = args.home
    try:
        root.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError as exc:
        raise _ProbeError("home_exists_choose_a_fresh_name") from exc
    tmp = root / "tmp"
    tmp.mkdir(mode=0o700)
    home = root / "home"
    repo = Path(__file__).resolve().parents[1]
    env = {
        "HOME": str(root), "MY_AGENT_HOME": str(home), "TMPDIR": str(tmp),
        "PATH": str(tmp), "PYTHONSAFEPATH": "1", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1", "PYTHONPATH": os.pathsep.join(map(str, (repo, repo / "agent_py_agent"))),
    }
    # 仅命令行入口进入此段。直接运行脚本时同样从确定的源码根导入。
    sys.path.insert(0, str(repo))
    os.environ.clear()
    os.environ.update(env)
    fixture = build_synthetic_home(home, args.owners)
    cfg = root / "idle.yaml"
    cfg.write_text(
        f'my_agent_home: "{home}"\ngateway_workspace: "{fixture.paths.root}"\n'
        'gateway_port: 0\ngateway_bind_host: "127.0.0.1"\nmodel_backend: echo\nmodel_name: echo\n'
        'enable_plugins: false\nenable_subagents: false\nenable_tools: false\n'
        'memory_curator_enabled: false\nenable_self_learning: false\n',
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "agent_py_agent", "--config", str(cfg), "gateway", "run",
               "--workspace-root", str(root)]
    child = subprocess.Popen(
        command, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        return _measure(child, fixture.paths, args.seconds)
    finally:
        # 不从 pid 文件取停止目标；也不让退出日志写满管道而卡住回收。
        child.stdout.close()
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)


def _interrupted(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = _Parser(allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--owners", type=int, choices=(20, 200), default=200)
    parser.add_argument("--seconds", type=int, default=20)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    try:
        args = parser.parse_args()
        signal.signal(signal.SIGTERM, _interrupted)
        with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
            report = _probe(args)
    except (Exception, KeyboardInterrupt) as exc:
        # 不回显命令、子进程输出、异常正文或家目录。
        code = str(exc) if isinstance(exc, _ProbeError) else type(exc).__name__
        print(json.dumps({"ok": False, "error": code}))
        return 1
    print(json.dumps({"ok": True, "owners": args.owners, **report}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
