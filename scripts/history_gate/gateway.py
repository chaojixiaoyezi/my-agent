"""私有前台 Gateway。只给假模型准备下一次工具调用，用本地套接字传递 HTTP。"""

from __future__ import annotations

import http.client
import json
import os
import runpy
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


# 函数用途: 让工具与目标树分离，导入产品前就固定私有目录，丢弃宿主配置及代理。
def isolate(tree: Path, root: Path) -> None:
    if not (tree / "agent_py_agent" / "__main__.py").is_file():
        raise ValueError(f"缺少 Gateway 源码 {tree}")
    os.umask(0o077)
    root.mkdir(mode=0o700)
    (root / "tmp").mkdir()
    os.environ.clear()
    os.environ.update(HOME=str(root), MY_AGENT_HOME=str(root / "home"), TMPDIR=str(root / "tmp"),
                      PATH="/usr/bin:/bin", PYTHONPATH=str(tree), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    sys.path.insert(0, str(tree))
    os.chdir(root)


# 函数用途: 只在独立子进程内替换 Echo 的应答，不改变模型循环、真实工具或持久化路径。
def _serve(fd: int) -> None:
    from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
    from agent_py_agent.agent.gateway_parts import http_service
    from agent_py_agent.agent.gateway_parts.daemon_control import (
        write_targeted_gateway_stop_request,
    )
    from agent_py_agent.cli import gateway_process

    if os.path.exists(os.path.join(os.environ["HOME"], "want-stacks")):
        import faulthandler
        stacks = open(os.path.join(os.environ["HOME"], "stacks.txt"), "w")

        def look():
            while True:
                stacks.write(f"Timeout ({time.time():.2f})\n"); stacks.flush(); faulthandler.dump_traceback(file=stacks, all_threads=True); stacks.write("\n"); stacks.flush(); time.sleep(0.5)

        threading.Thread(target=look, name="lab-stacks", daemon=True).start()
    pending = deque()
    original = gateway_process._run_gateway_service_loop

    # 函数用途: 按试验进程明确提供的结构化计划请求一次工具，续问和子代理都正常结束。
    def generate(self, prompt, on_chunk=None, tools=None, tool_choice=None, messages=None,
                 on_thinking_delta=None, request_options=None):
        import re
        for name in set(re.findall(r"WATCH-(ou_[a-z]+_[0-9]+)", str(prompt)[-6000:] + str(messages)[-6000:])):
            with open(os.path.join(os.environ["HOME"], "watch.log"), "a", encoding="utf-8") as out:
                out.write(f"{time.time():.2f} {name}\n")
        calls = [pending.popleft()] if pending else []
        return ModelResponse("" if calls else "合成回合已完成。", self.name, tool_use_blocks=calls,
                             usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})

    # 函数用途: 在已就绪的网关中把每个私有请求交给原处理器，不绑定任何网络端口。
    def dispatch(context):
        from agent_py_agent.agent.settings.model_credentials import (
            import_legacy_owner_configuration,
        )
        from agent_py_agent.agent.settings.model_profiles import (
            execute_model_profile_operation,
            model_profiles_path,
        )

        home = context.agent.home_paths
        (home.owner_home_dir / "notes.txt").write_text("合成文档\n", encoding="utf-8")
        if not model_profiles_path(home).exists():
            report = import_legacy_owner_configuration(home, agent_values={"model_backend": "echo"},
                                                       capability_values={}, environ={}, expected_generation=None)
            for op in ("set_default", "set_shared", "set_initial"):
                result = execute_model_profile_operation(context.agent, op, {"profile_id": report["profile_id"],
                                                                            "enabled": True})
                if not result["ok"]:
                    raise RuntimeError(f"离线模型初始化失败 {op}")
        params = http_service.GatewayHTTPServerParams(agent=context.agent)
        server = http_service.GatewayHTTPServer(0, context.paths, params=params)
        server._prepare_authentication()
        with socket.socket(fileno=fd) as peer, peer.makefile("rb", buffering=0) as plans:
            server._apply_local_credential(plans.readline().decode().strip(), "ok")
            with patch.object(http_service, "_server_instance", server):
                for line in plans:
                    if pending:
                        raise RuntimeError("上一回合没有消费已安排的模型调用")
                    pending.extend(json.loads(line))
                    http_service.GatewayHTTPHandler(peer, ("127.0.0.1", 0), server)

    # 函数用途: 正常收尾与父进程被杀都会关闭专用连接，网关只请求自己的进程代次退出。
    def until_disconnect(context):
        try:
            dispatch(context)
        finally:
            paths = context.paths
            if not write_targeted_gateway_stop_request(
                paths.pid, paths.stop_request, target_pid=os.getpid(), reason="history gate",
            ):
                raise RuntimeError(f"无法确认网关代次 {paths.pid}")

    # 函数用途: 等待原启动流程组装好 agent 和 paths，主线程继续执行原有服务循环。
    def serve(context, *, memory_tracing=None):
        threading.Thread(target=until_disconnect, args=(context,), name="history-http", daemon=True).start()
        return original(context, memory_tracing=memory_tracing)

    EchoBackend.generate = generate
    gateway_process._run_gateway_service_loop = serve
    runpy.run_module("agent_py_agent", run_name="__main__")


class Client:
    # 函数用途: 为本次独立进程分配一次性内存凭据。
    def __init__(self, peer, paths):
        self.peer = peer
        self.paths = paths
        self.credential = secrets.token_hex()
        peer.sendall(self.credential.encode() + b"\n")

    # 函数用途: 发送原始 HTTP 报文，不在宿主启动代理、模型或网络连接。
    def post(self, body, tools=()):
        self.peer.sendall(json.dumps(tools).encode() + b"\n")
        headers = {"X-User-Id": body["user_id"], "X-Channel": body["channel"],
                   "X-Gateway-Token": self.credential, "Content-Type": "application/json"}
        with self.peer.dup() as endpoint:
            client = http.client.HTTPConnection("localhost", port=0)
            client.sock = endpoint
            try:
                client.request("POST", "/ask", json.dumps(body).encode(), headers)
                with client.getresponse() as response:
                    return response.status, json.load(response)
            finally:
                client.close()

    # 函数用途: 用原会话入口触发控制并核验提交结果。
    def control(self, command):
        body = {"channel": "chat", "user_id": "local-agent", "conversation_id": "history",
                "goal": command, "metadata": {"message_id": uuid.uuid4().hex}}
        # 停止有两分钟核实退出。受理后用同一消息编号再问，不会再停一次。
        deadline = time.monotonic() + 150
        while True:
            status, receipt = self.post(body)
            if status == 200 and receipt.get("control_state") == "completed":
                return receipt
            # 正好停在子代理起步的一刻，产品两分钟后答“退出无法确认”，此后不再变。这也是真实历史的一种。
            if receipt.get("error_code") == "STOP_PHYSICAL_EXIT_UNCONFIRMED":
                return receipt
            if status != 202 or time.monotonic() >= deadline:
                raise ValueError(f"{command} 未完成，HTTP {status}，{receipt}")
            # measured: 测试机上停两个子代理加一条后台命令，0.5 秒问一次约 3 到 20 次
            time.sleep(0.5)

    # 函数用途: 走真实本地终端的提交、能力投影、读流与终态核对，只换掉连接地址。
    def terminal(self):
        from agent_py_agent.agent.gateway_parts import request_http_client
        from agent_py_agent.cli.chat_parts.gateway_client import (
            ChatRequestContent,
            GatewayChunkPollRequest,
            poll_gateway_chunks,
            submit_chat_request,
        )

        content = ChatRequestContent("请确认", [], [], True, False, None, chat_session_id="history",
                                     interactive_approvals=True, rich_transcript=True, tui_streaming=True,
                                     cli_chat_style=True)
        with patch.object(request_http_client, "post_gateway_ask", lambda agent, body: self.post(body)):
            rid, chunk, _ = submit_chat_request(self.paths, content, self)
        return poll_gateway_chunks(GatewayChunkPollRequest(
            chunk, self.paths.terminal / f"{rid}.json", time.time() + 60, lambda text: None, [0],
        ))

    # 函数用途: 将普通或带工具的请求送入真实队列，精确等待原请求终态。
    def ask(self, tool=None, *, user="local-agent"):
        from agent_py_agent.agent.gateway_parts.request_client import (
            GatewayAskParams,
            submit_gateway_ask,
        )
        from agent_py_agent.agent.gateway_parts.request_worker import wait_for_gateway_response

        params = GatewayAskParams(prompt="请确认", chat_session_id="history", channel_user_id=user,
                                  canonical_user_id=user, channel="chat" if user == "local-agent" else "feishu",
                                  channel_chat_type="p2p", channel_chat_id=user)
        calls = [{"id": "call_" + uuid.uuid4().hex, "name": tool[0], "input": tool[1]}] if tool else []
        rid, _, _ = submit_gateway_ask(self.paths, params=params, submit_request=lambda body: self.post(body, calls))
        return wait_for_gateway_response(self.paths, rid, 60)


# 函数用途: 直接启动运行时 Python 并只回收此处拥有的前台进程，端口始终为零。
@contextmanager
def gateway(root: Path, preload=None):
    from agent_py_agent.agent.common.home_paths import home_paths
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.status_rendering import wait_for_gateway_readiness

    home = home_paths(root / "home")
    paths = gateway_paths_from_root(home.owner_workspace_dir / "runtime/services/gateway")
    cfg = root / "gate.yaml"
    cfg.write_text(
        f"my_agent_home: {json.dumps(str(home.root))}\ngateway_workspace: {json.dumps(str(paths.root))}\n"
        'gateway_port: 0\ngateway_bind_host: "127.0.0.1"\nmodel_backend: echo\nmodel_name: echo\n'
        "llm_call_records_enabled: true\nenable_plugins: false\nenable_tools: true\nenable_subagents: true\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    if preload:
        env.update(preload)
    log_path = root / "gateway.log"
    a, b = socket.socketpair()
    with a, b, log_path.open("wb") as log:
        command = [sys.executable, "-I", "-B", "-u", __file__, sys.path[0], str(b.fileno()),
                   "--config", str(cfg), "gateway", "run"]
        child = subprocess.Popen(command, env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, pass_fds=(b.fileno(),))
        b.close()
        try:
            ready = wait_for_gateway_readiness(paths, 60, process=child)
            if not ready.ready or ready.pid != child.pid:
                raise RuntimeError(f"网关启动失败 {ready.reason}，见 {log_path}")
            state = json.loads(paths.state.read_bytes())
            if state["http_port"] != 0 or state["pid"] != child.pid:
                raise RuntimeError(f"网关进程或端口不符，见 {log_path}")
            a.settimeout(60)
            yield Client(a, paths)
            a.shutdown(socket.SHUT_WR)
            if child.wait(timeout=60):
                raise RuntimeError(f"网关非正常退出 {child.returncode}，见 {log_path}")
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    sys.path.insert(0, sys.argv.pop(1))
    _serve(int(sys.argv.pop(1)))
