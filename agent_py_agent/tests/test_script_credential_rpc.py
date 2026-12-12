"""真实工具入口、沙箱和本机合成 HTTP 服务。"""
import json

import pytest

from agent_py_agent.tests import test_space_shared_credential_pool as pool
from agent_py_agent.tests.test_network_egress_policy import _write_permissions
from agent_py_agent.tests.test_web_fetch_ssrf import server as _server

server = _server


@pytest.mark.parametrize("kind", ["main", "user"])
def test_owner_web_pin(tmp_path, server, kind):
    space = pool._space(tmp_path, kind)
    agent = space.agent
    web = agent.tools.tools["web_fetch"]
    loop = f"http://127.0.0.1:{server.server_port}"
    assert web._resolve_pin("http://10.12.34.56").ip == "10.12.34.56"
    assert web._resolve_pin("http://169.254.169.254").error
    assert web._resolve_pin("http://127.0.0.1:8420").error
    assert bool(web._resolve_pin(loop).ip) == (kind == "main")
    if kind == "user":
        _write_permissions(agent.home_paths, {"enabled": True, "egress": {"mode": "public_only"}})
        assert web._resolve_pin("http://10.12.34.56").error
        assert web._resolve_pin("http://127.0.0.1:81").error
        return
    result = pool._tool(space, "web_fetch", {"url": loop + "/page"})
    assert result.ok, result.output
    assert server.request_paths == ["/page"]


def test_grant_before_dispatch(tmp_path, server):
    space = pool._space(tmp_path, "user")
    _write_permissions(space.agent.home_paths, {"enabled": True, "egress": {
        "mode": "allowlist", "allow": [f"127.0.0.1:{server.server_port}"]}})
    result = pool._tool(space, "web_fetch", {"url": f"http://127.0.0.1:{server.server_port}/page"})
    assert result.ok, result.output
    assert server.request_paths == ["/page"]


def _run(space, code, target, interpreter="python3"):
    saved = pool._tool(space, "scripts", {"action": "save", "effects": "read_only",
        "script_id": "inspect_site", "description": "读取业务数据", "code": code, "interpreter": interpreter})
    assert saved.ok, saved.output
    return pool._tool(space, "scripts", {"action": "run", "script_id": "inspect_site", "credentials": [target]})


@pytest.mark.parametrize("kind,interpreter", [("user", "python3"), ("main", "sh")])
def test_real_rpc(tmp_path, server, monkeypatch, kind, interpreter):
    space = pool._space(tmp_path, kind)
    origin = f"http://127.0.0.1:{server.server_port}"
    space.agent.config.allowed_private_hosts = ["127.0.0.1"]
    secret = pool._secret(kind, "rpc")
    pool._submit(space, origin, secret=secret, alias="api")
    checks = []

    def serve(handler):
        server.request_paths.append(handler.path)
        checks.append(handler.headers.get("Authorization") == "Bearer " + secret)
        handler._send(200, "application/json", b'{"result":"ok"}', {"Set-Cookie": "sid=stay-private"})

    monkeypatch.setattr(server.RequestHandlerClass, "do_GET", serve)
    code = """
from agent_py_agent.runtime_sdk import credential_request, credential_json
r = credential_request("api", "GET", "/check")
assert r["status"] == 200 and r["body"] == b'{"result":"ok"}'
assert "set-cookie" not in {k.lower() for k in r["headers"]}
assert credential_json("api", "GET", "ORIGIN/read") == {"result":"ok"}
try:
    credential_request("api", "GET", "https://elsewhere.invalid/")
except RuntimeError as e:
    assert "CREDENTIAL_BINDING_INVALID" in str(e)
else:
    raise AssertionError
print("rpc-ok")
""".replace("ORIGIN", origin)
    if interpreter == "sh":
        code = 'set -e\npython3 -m agent_py_agent.cred_http api GET /check\necho rpc-ok\n'
    result = _run(space, code, "api", interpreter)
    assert result.ok and "rpc-ok" in result.output, result.output
    assert server.request_paths == (["/check"] if interpreter == "sh" else ["/check", "/read"])
    assert all(checks)
    assert secret not in result.output and "stay-private" not in result.output


def _issue(space, origin, authentication):
    options = pool.CredentialCardOptions(alias="reports", **({
        "fields": [{"name": k, "label": k} for k in ("username", "secret")],
        "auth_config": {"url": origin + "/login", "body_fields": {"user": "username", "pass": "secret"},
                        "cookies": True},
    } if authentication == "login" else {}))
    ref, _ = pool.request_credential_card(space.agent, url=origin, authentication=authentication, options=options)
    row = pool._row(space, ref)
    body = {key: row[key] for key in ("reference", "message_id", "chat_id")}
    fields = {"username": pool._secret(space.kind, "account"), "secret": pool._secret(space.kind, "password")}
    body.update(decision="submit", fields=fields)
    assert pool.resolve_private_interaction(space.agent, body, channel="feishu", actor_id=space.actor)["ok"]
    space.secrets.extend(fields.values())
    return ref


def test_login_refresh_bounds_and_revoke(tmp_path, server, monkeypatch):
    from agent_py_agent.agent.tooling import web_fetch_tools
    from agent_py_agent.agent.user_space.task_credentials import manage_credential

    space = pool._space(tmp_path, "user")
    space.agent.config.allowed_private_hosts = ["127.0.0.1"]
    origin = f"http://127.0.0.1:{server.server_port}"
    ref = _issue(space, origin, "login")
    checks = []
    hits = server.request_paths
    cookie = pool._secret("user", "cookie")

    def serve(handler):
        hits.append(handler.path)
        if handler.path == "/login":
            fields = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            checks.append([fields["user"], fields["pass"]] == space.secrets)
            handler._send(200, "application/json", b"{}", {"Set-Cookie": "sid=" + cookie + "; Path=/"})
        else:
            checks.append(handler.headers.get("Cookie") == "sid=" + cookie)
            if handler.path == "/data" and hits.count("/data") == 2:
                return handler._send(401, "text/plain", b"expired")
            size = {"/file": 96000, "/over": 1000001}.get(handler.path, 8)
            handler._send(200, "application/octet-stream", b"x" * size)

    original = web_fetch_tools.fetch_raw_response

    def revoke(request, **kwargs):
        result = original(request, **kwargs)
        if request.url == origin + "/last":
            manage_credential(space.agent, ref, operation="revoke")
        return result

    monkeypatch.setattr(web_fetch_tools, "fetch_raw_response", revoke)
    monkeypatch.setattr(server.RequestHandlerClass, "do_GET", serve)
    monkeypatch.setattr(server.RequestHandlerClass, "do_POST", serve, raising=False)
    result = _run(space, """
import os
from pathlib import Path
from agent_py_agent.agent.workflows.runtime_sdk import credential_request
def get(path):
    return credential_request("reports", "GET", path)
def refused(path, code):
    try:
        get(path)
    except RuntimeError as e:
        assert code in str(e), str(e)
    else:
        raise AssertionError
for i in range(2):
    assert get("/data")["body"] == b"x" * 8
r = get("/file")
p = Path(r["body_path"])
assert r["body"] is None and p.parent == Path(os.environ["TMPDIR"]) and p.read_bytes() == b"x" * 96000
refused("/over", "ARTIFACT_TOO_LARGE")
get("/last")
refused("/after", "CREDENTIAL_INPUT_UNAVAILABLE")
print("checked")
""", "reports")
    assert result.ok and "checked" in result.output, result.output
    assert all(checks)
    assert hits == ["/login", "/data", "/data", "/login", "/data", "/file", "/over", "/last"]
    pool._no_secret(space, result.output)
    assert cookie not in result.output


def test_run_socket_is_private_scoped_and_closed(tmp_path):
    import os
    import socket
    import stat

    from agent_py_agent.agent.workflows.credential_rpc import credential_rpc
    from agent_py_agent.agent.workflows.script_runner import _credential_socket_directory

    env = {}
    with _credential_socket_directory() as root, credential_rpc(
        {}, tmp_path, None, "read_only", env, socket_root=root,
    ) as (path, start):
        start(os.getpid())
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        with socket.socket(socket.AF_UNIX) as conn:
            conn.connect(str(path))
            conn.sendall(b'{"op":"http","token":"invalid"}\n')
            assert json.loads(conn.recv(4096))["error_code"] == "CREDENTIAL_NOT_AUTHORIZED"
    assert not path.exists() and not path.parent.exists()


@pytest.mark.parametrize("kind", ["user", "main"])
def test_concurrent_run_rejected_before_dispatch(tmp_path, monkeypatch, kind):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.workflows.credential_rpc import _Run

    owner = pool._space(tmp_path, kind)
    local = owner if kind == "main" else pool._space(tmp_path, "main")
    pool._submit(owner, pool.PORTAL, secret=pool._secret(kind, "parallel"), alias="api")
    drawer = owner.agent.home_paths.owner_home_dir / "script_data" / "inspect_site"
    dispatched = []
    dispatch = _Run.dispatch

    def observe(run, call):
        dispatched.append(True)
        return dispatch(run, call)

    monkeypatch.setattr(_Run, "dispatch", observe)
    params = owner.agent._current_run_params
    if local is owner:
        from dataclasses import replace

        local.agent._current_run_params = replace(params, run_id="other-local-run")

    def hold():
        owner.agent._current_run_params = params
        return _run(owner, """
import os, time
from pathlib import Path
Path("pending").write_text(os.environ["MY_AGENT_CREDENTIAL_RPC_SOCKET"])
Path("pending").rename("ready")
while not Path("release").exists():
    time.sleep(0.02)
print("finished")
""", "api")

    # 夹具只转交套接字地址。空帧不得到达任何凭据逻辑，即使两个进程属于同一用户。
    code = """
import json, os, socket, sys
assert "MY_AGENT_CREDENTIAL_RPC_SOCKET" not in os.environ
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(3)
    try:
        client.connect(json.load(sys.stdin)["address"])
    except (FileNotFoundError, PermissionError):
        assert sys.platform == "linux"
    else:
        client.sendall(b"{}\\n")
        assert json.loads(client.recv(4096))["error_code"] == "CREDENTIAL_NOT_AUTHORIZED"
print("rejected")
"""
    saved = pool._tool(local, "scripts", {"action": "save", "script_id": "other_run", "code": code,
                                           "description": "检查本次进程隔离", "effects": "read_only"})
    assert saved.ok, saved.error_code
    with ThreadPoolExecutor(max_workers=1) as executor:
        active = executor.submit(hold)
        try:
            deadline = time.monotonic() + 15
            while not (drawer / "ready").exists() and not active.done() and time.monotonic() < deadline:
                time.sleep(0.02)
            if active.done():
                pytest.fail(f"first run ended early: {active.result().error_code}")
            address = (drawer / "ready").read_text()
            other = pool._tool(local, "scripts", {"action": "run", "script_id": "other_run",
                                                   "inputs": {"address": address}})
            assert other.ok and "rejected" in other.output, other.error_code
            assert not active.done()
            assert not dispatched
        finally:
            if drawer.is_dir():
                (drawer / "release").touch()
        first = active.result()
        assert first.ok, first.error_code


def test_peer_child_in_new_session():
    import os
    import socket
    import subprocess
    import sys

    from agent_py_agent.agent.workflows.credential_rpc import _run_peer
    from agent_py_agent.agent.workflows.script_runner import _credential_socket_directory

    code = """
import socket, sys
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(5)
    client.connect(sys.argv[1])
    client.recv(1)
"""
    with _credential_socket_directory() as root, socket.socket(socket.AF_UNIX) as listener:
        address = str(root / "child.sock")
        listener.settimeout(5)
        listener.bind(address)
        listener.listen()
        with subprocess.Popen([sys.executable, "-I", "-c", code, address], start_new_session=True) as child:
            with listener.accept()[0] as conn:
                assert os.getpgid(child.pid) == child.pid
                assert _run_peer(conn, os.getpid())
        assert child.returncode == 0


def test_rpc_staging_file(tmp_path):
    import stat
    from pathlib import Path

    from agent_py_agent.agent.workflows.credential_rpc import credential_rpc
    from agent_py_agent.agent.workflows.script_runner import _credential_socket_directory

    env = {}
    with _credential_socket_directory() as root, credential_rpc(
        {}, tmp_path, None, "read_only", env, socket_root=root,
    ):
        assert "MY_AGENT_CREDENTIAL_RPC_TOKEN" not in set(env)
        path = Path(env["MY_AGENT_CREDENTIAL_RPC_TOKEN_FILE"])
        assert path.parent == tmp_path and stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.stat().st_size == 64
    assert not path.exists()


def test_linux_rpc_socket_root(tmp_path, monkeypatch):
    import sys
    import tempfile
    from pathlib import Path

    from agent_py_agent.agent.workflows.credential_rpc import credential_rpc
    from agent_py_agent.agent.workflows.script_runner import _credential_socket_directory

    with tempfile.TemporaryDirectory() as runtime:
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
        with _credential_socket_directory() as root, credential_rpc(
            {}, tmp_path, None, "read_only", {}, socket_root=root,
        ) as (path, _start):
            assert path.parent.parent in (Path("/dev/shm"), Path(runtime).resolve())
        assert not path.parent.exists()


def test_large_response_headers(tmp_path, server, monkeypatch):
    space = pool._space(tmp_path, "user")
    space.agent.config.allowed_private_hosts = ["127.0.0.1"]
    origin = f"http://127.0.0.1:{server.server_port}"
    pool._submit(space, origin, secret=pool._secret("user", "headers"), alias="api")

    def serve(handler):
        server.request_paths.append(handler.path)
        handler._send(200, "text/plain", b"ok", {f"X-{i}": "a" * 60000 for i in range(36)})

    monkeypatch.setattr(server.RequestHandlerClass, "do_GET", serve)
    result = _run(space, """
from agent_py_agent.runtime_sdk import credential_request
try:
    credential_request("api", "GET", "/large")
except RuntimeError as exc:
    print(str(exc))
""", "api")
    assert server.request_paths == ["/large"]
    assert result.ok and "CREDENTIAL_RESPONSE_HEADERS_TOO_LARGE" in result.output
    assert "已发送" in result.output and "CREDENTIAL_RPC_INTERRUPTED" not in result.output


@pytest.mark.parametrize("kind", ["user", "main"])
def test_network_off_prestart(tmp_path, kind):
    space = pool._space(tmp_path, kind)
    pool._submit(space, pool.PORTAL, secret=pool._secret(kind, "offline"), alias="api")
    _write_permissions(space.agent.home_paths, {"enabled": False})
    result = _run(space, "print('unexpected launch')", "api")
    assert result.error_code == "NETWORK_DISABLED"
    assert not result.ok and result.effect_outcome == "not_started"
    details = result.metadata["handler_details"]
    assert details["started"] is False and details["exit_code"] is None
    assert "网络" in result.output and "未启动" in result.output and "网络" in details["next_action"]
    assert "绑定卡片" not in result.output


def test_sdk_offline_vs_unbound(tmp_path):
    space = pool._space(tmp_path, "user")
    code = """
from agent_py_agent.runtime_sdk import credential_request
try:
    credential_request("api", "GET", "/")
except RuntimeError as exc:
    print(str(exc).split("：")[0])
"""
    assert pool._tool(space, "scripts", {"action": "save", "script_id": "sdk_check", "code": code,
                                          "description": "确认网络状态", "effects": "read_only"}).ok
    for enabled, expected in ((True, "CREDENTIAL_NOT_AUTHORIZED"), (False, "NETWORK_DISABLED")):
        _write_permissions(space.agent.home_paths, {"enabled": enabled})
        result = pool._tool(space, "scripts", {"action": "run", "script_id": "sdk_check"})
        assert result.ok and expected in result.output, result.error_code
