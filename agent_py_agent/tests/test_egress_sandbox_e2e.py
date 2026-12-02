"""Layer 3 强制路由：真实 Seatbelt + 真实宿主出站代理端到端，以及 L1/L2 argv 与 profile 逐字节不变。

覆盖：
- macOS：允许目标经代理可达；非白名单回环端口与内网 IP 得到带原因码的 403；绕过代理直连被 Seatbelt 拒（EPERM）；
  代理关闭时规划失败关闭（断网 + egress=unavailable:<原因>），命令任何连接都失败；
- 没有出站层（无记录 / mode=open 且无限制）时 macOS argv/profile 与 Linux bwrap argv 逐字节不变；L1 断网档不受影响；
- Linux（模拟）：改 --unshare-net、只读挂入本路由 socket 子目录、命令前加转发器；Gateway 隔离事实为 applied；
- Phase A1：Linux 联网插件按 Landlock 就绪放行，启动时 gateway_isolation_fact 不是 applied 即失败关闭。

真实 Seatbelt 用例只连测试进程自起的随机端口，不连外网、不碰生产 8420。
"""

from __future__ import annotations

import errno
import http.server
import json
import shutil
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt import sandbox as attempt_sandbox
from agent_py_agent.agent.attempt.egress_broker import (
    EgressBroker,
    EgressRoute,
    plan_sandbox_egress,
)
from agent_py_agent.agent.attempt.sandbox import (
    AttemptExecutionSandbox,
    AttemptSandboxSpec,
    SandboxUnavailableError,
    build_macos_sandbox_profile,
)

IS_MACOS = sys.platform == "darwin"
needs_macos = pytest.mark.skipif(not IS_MACOS, reason="macOS Seatbelt 用例")
needs_nested_sandbox_exec = pytest.mark.sandbox_capability("nested_sandbox_exec")

_CLIENT = r"""
import json, os, socket, sys, urllib.error, urllib.request
out = {"no_proxy": os.environ.get("NO_PROXY"), "proxied": os.environ.get("HTTP_PROXY", "").startswith("http://egress:")}
for name, url in (("allowed", sys.argv[1]), ("denied_port", sys.argv[2]), ("private_ip", "http://10.255.255.1:5432/x")):
    try:
        out[name] = urllib.request.urlopen(url, timeout=10).read().decode()
    except urllib.error.HTTPError as exc:
        out[name] = [exc.code, exc.headers.get("X-My-Agent-Egress")]
    except Exception as exc:  # noqa: BLE001 - 回报类别与原因，便于定位
        out[name] = f"{type(exc).__name__}: {exc}"
probe = socket.socket()
probe.settimeout(3)
try:
    probe.connect(("127.0.0.1", int(sys.argv[3])))
    out["direct"] = "connected"
except OSError as exc:
    out["direct"] = exc.errno
print(json.dumps(out))
"""


class _Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server 回调名
        body = f"hello {self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


def _serve():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hello)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def root():
    path = Path(tempfile.mkdtemp(prefix="egress-e2e-", dir="/private/tmp" if IS_MACOS else None)).resolve()
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _spec(root: Path, **kwargs) -> AttemptSandboxSpec:
    return AttemptSandboxSpec(attempt_view=root, staging_root=root, shared_workspace=root, owner_home=root, **kwargs)


def _route(port: int = 41000) -> EgressRoute:
    return EgressRoute("tcp", "tcp-test", "u1", "allowlist", port=port, token="t0ken")


# ----------------------------------------------------------------- 逐字节不变


def test_no_egress_layer_keeps_macos_profile_and_argv_bytewise(root):
    broker = EgressBroker(upstream=None)
    try:
        for record in (None, {"mode": "open"}, {"mode": "open", "owner_id": "local/main"}):
            plan = plan_sandbox_egress(record, network_access=True, platform_name="Darwin", broker=broker)
            assert plan.route is None and plan.network_access and plan.fact == ""
            base = _spec(root, macos_sandbox_exec="/usr/bin/sandbox-exec")
            routed = _spec(root, macos_sandbox_exec="/usr/bin/sandbox-exec", network_access=plan.network_access,
                           egress_route=plan.route)
            assert build_macos_sandbox_profile(base) == build_macos_sandbox_profile(routed)
            assert AttemptExecutionSandbox(base)._macos_argv(["/bin/true"]) == \
                AttemptExecutionSandbox(routed)._macos_argv(["/bin/true"])
    finally:
        broker.close()


def test_network_off_ignores_route_bytewise(root):
    off = _spec(root, network_access=False, macos_sandbox_exec="/usr/bin/sandbox-exec")
    stray = replace(off, egress_route=_route())
    assert build_macos_sandbox_profile(off) == build_macos_sandbox_profile(stray)
    assert "(deny network*)" in build_macos_sandbox_profile(stray)


def test_no_egress_layer_keeps_linux_argv_bytewise(root, monkeypatch):
    from agent_py_agent.agent.tooling import sandbox as linux_sandbox

    monkeypatch.setattr(linux_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    base = _spec(root, bwrap_path="/fake/bwrap")
    assert AttemptExecutionSandbox(base)._linux_argv(["/bin/true"]) == \
        AttemptExecutionSandbox(replace(base, egress_route=None))._linux_argv(["/bin/true"])
    off = replace(base, network_access=False)
    assert AttemptExecutionSandbox(off)._linux_argv(["/bin/true"]) == \
        AttemptExecutionSandbox(replace(off, egress_route=_route()))._linux_argv(["/bin/true"])


def test_macos_route_rules_and_env_prefix(root):
    spec = _spec(root, macos_sandbox_exec="/usr/bin/sandbox-exec", egress_route=_route(41234))
    profile = build_macos_sandbox_profile(spec)
    tail = profile.rsplit('(deny network-outbound (remote ip "*:*"))', 1)
    assert len(tail) == 2 and "(deny network-outbound (remote unix-socket))" in tail[1]
    assert f"(allow network-outbound (remote unix-socket (subpath {json.dumps(str(root))})))" in tail[1]
    # 代理端口放行必须排在全部网络规则之后（本 spec 下即整份配置最后一条；unix-socket 拒绝对部分端口值也命中 TCP，
    # 见 _macos_egress_rules 注释）。
    assert profile.rstrip().endswith('(allow network-outbound (remote tcp "localhost:41234"))')
    argv = AttemptExecutionSandbox(spec)._macos_argv(["/bin/echo", "x"])
    command = argv[argv.index("--") + 1:]
    assert command[:5] == ["/usr/bin/env", "-u", "ALL_PROXY", "-u", "all_proxy"]
    assert "HTTPS_PROXY=http://egress:t0ken@127.0.0.1:41234" in command and "NO_PROXY=" in command
    assert command[-2:] == ["/bin/echo", "x"]
    with pytest.raises(SandboxUnavailableError):
        AttemptExecutionSandbox(spec)._macos_argv(["A=B", "cmd"])


# ----------------------------------------------------------------- Linux（模拟）


def test_linux_route_switches_to_private_namespace_with_forwarder(root, monkeypatch):
    from agent_py_agent.agent.attempt.egress_broker import _EGRESS_ROUTE_MAX_TUNNELS_COUNT
    from agent_py_agent.agent.tooling import sandbox as linux_sandbox

    monkeypatch.setattr(linux_sandbox, "_proc_mount_args", lambda: ["--dir", "/proc"])
    monkeypatch.setattr(attempt_sandbox, "landlock_net_readiness", lambda _path=None: (False, "LANDLOCK_NET_UNSUPPORTED"))
    socket_dir = root / "route-dir"
    socket_dir.mkdir()
    route = EgressRoute("uds", "uds-test", "u1", "public_only", socket_path=str(socket_dir / "egress.sock"))
    spec = _spec(root, bwrap_path="/fake/bwrap", egress_route=route, deny_gateway_ports=(8420,))
    sandbox = AttemptExecutionSandbox(spec)
    argv = sandbox._linux_argv(["/bin/true"])
    assert "--unshare-net" in argv and "--share-net" not in argv
    bind = argv.index(str(socket_dir))
    assert argv[bind - 1] == "--ro-bind" and argv[bind + 1] == str(socket_dir) and bind < argv.index("--chdir")
    command = argv[argv.index("--", argv.index("--chdir")) + 1:]
    assert command[1:4] == ["-I", "-S", "-B"] and command[4].endswith("egress_forwarder.py")
    assert command[5:] == ["--uds", route.socket_path, "--max-tunnels",
                           str(_EGRESS_ROUTE_MAX_TUNNELS_COUNT), "--", "/bin/true"]
    sandbox._platform = "Linux"
    assert sandbox.gateway_isolation_fact() == "applied"  # 独立网络命名空间：宿主回环整体不可达
    with pytest.raises(SandboxUnavailableError):
        AttemptExecutionSandbox(replace(spec, egress_route=replace(route, kind="tcp")))._linux_argv(["/bin/true"])


# ----------------------------------------------------------------- Phase A1


def test_linux_network_plugin_follows_landlock_readiness(tmp_path, monkeypatch):
    from agent_py_agent.agent import plugin_sandbox
    from agent_py_agent.agent.plugin_sandbox import PluginRestrictedSandbox

    owner_home = tmp_path / "owner"
    owner_home.mkdir()
    monkeypatch.setattr(plugin_sandbox.platform, "system", lambda: "Linux")
    monkeypatch.setattr(plugin_sandbox.AttemptExecutionSandbox, "require_ready", lambda _self: None)
    policy = PluginRestrictedSandbox(read_roots=(), write_roots=(), execute_roots=(), network=True, hidden_read_root=None,
                                     read_mode="allowlist")
    monkeypatch.setattr(plugin_sandbox, "system_read_roots_for_platform", lambda: (Path("/usr"),))
    monkeypatch.setattr(plugin_sandbox, "landlock_net_readiness", lambda _p=None: (False, "LANDLOCK_NET_UNSUPPORTED"))
    assert plugin_sandbox.plugin_sandbox_problem(True, owner_home, sandbox_policy=policy) == \
        "gateway_port_isolation_unavailable"
    monkeypatch.setattr(plugin_sandbox, "landlock_net_readiness", lambda _p=None: (True, "LANDLOCK_READY"))
    assert plugin_sandbox.plugin_sandbox_problem(True, owner_home, sandbox_policy=policy) == ""


def test_linux_network_plugin_launch_fails_closed_without_applied_isolation(root, monkeypatch):
    from agent_py_agent.agent import plugin_sandbox

    monkeypatch.setattr(plugin_sandbox.platform, "system", lambda: "Linux")
    spec = _spec(root, deny_gateway_ports=(8420,), bwrap_path="/fake/bwrap")

    class Backend:
        def __init__(self, spec):
            self.spec = spec

        def require_ready(self):
            return None

        def gateway_isolation_fact(self):
            return "unavailable:LANDLOCK_NET_UNSUPPORTED"

        def build_argv(self, argv):
            raise AssertionError("未隔离时不能构造启动命令")

    with pytest.raises(SandboxUnavailableError, match="PLUGIN_GATEWAY_PORT_ISOLATION_UNAVAILABLE"):
        plugin_sandbox.sandboxed_plugin_argv(["/bin/true"], spec, sandbox_factory=Backend)


def test_plugin_owner_record_follows_option_b_and_spec_fails_closed(root, tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.plugin_sandbox import plugin_egress_spec, plugin_owner_egress_record
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

    paths = ensure_my_agent_home(tmp_path / "home")
    assert plugin_owner_egress_record(ensure_owner_home(paths.root, OwnerIdentity.local_main())) is None
    user = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_plugin"))
    record = plugin_owner_egress_record(user)
    assert record["mode"] == "open" and record["owner_id"] == user.owner_id  # 缺省 open 仍下发记录
    assert plugin_owner_egress_record(SimpleNamespace(root=paths.root)) == {"mode": "invalid"}
    spec = _spec(root)
    assert plugin_egress_spec(spec, None) is spec  # 无出站层：规格原样，argv 逐字节不变
    offline = replace(spec, network_access=False)
    assert plugin_egress_spec(offline, record) is offline  # L1 断网档不受出站层影响
    closed = plugin_egress_spec(spec, {"mode": "invalid"})
    assert (closed.network_access, closed.egress_route) == (False, None)  # 读不到策略：断网启动


# ----------------------------------------------------------------- 真实 Seatbelt + 真实代理


def _run_client(sandbox, allowed_port, denied_port):
    result = sandbox.run([sys.executable, "-c", _CLIENT, f"http://127.0.0.1:{allowed_port}/ok",
                          f"http://127.0.0.1:{denied_port}/no", str(allowed_port)], timeout=60)
    return json.loads(result.stdout.strip().splitlines()[-1])


@needs_macos
@needs_nested_sandbox_exec
def test_live_seatbelt_routes_through_broker_and_blocks_everything_else(root):
    allowed, other = _serve(), _serve()
    broker = EgressBroker(upstream=None)
    try:
        plan = plan_sandbox_egress({"mode": "allowlist", "allow": [f"127.0.0.1:{allowed.server_address[1]}"],
                                    "owner_id": "u-live"}, network_access=True, platform_name="Darwin", broker=broker)
        sandbox = AttemptExecutionSandbox(_spec(root, network_access=plan.network_access, egress_route=plan.route))
        if not sandbox.probe().ready:
            pytest.skip("sandbox-exec 不可用")
        out = _run_client(sandbox, allowed.server_address[1], other.server_address[1])
        assert out["proxied"] and out["no_proxy"] == ""
        assert out["allowed"] == "hello /ok"
        assert out["denied_port"] == [403, "EGRESS_NOT_ALLOWLISTED"]
        assert out["private_ip"] == [403, "EGRESS_NOT_ALLOWLISTED"]
        assert out["direct"] == errno.EPERM  # 不经代理直连被 Seatbelt 拒绝
        public_only = plan_sandbox_egress({"mode": "public_only", "owner_id": "u-live2"}, network_access=True,
                                          platform_name="Darwin", broker=broker)
        out = _run_client(AttemptExecutionSandbox(_spec(root, egress_route=public_only.route)),
                          allowed.server_address[1], other.server_address[1])
        assert out["allowed"] == [403, "EGRESS_PRIVATE_BLOCKED"] and out["private_ip"] == [403, "EGRESS_PRIVATE_BLOCKED"]
        assert out["direct"] == errno.EPERM
    finally:
        broker.close()
        allowed.shutdown()
        other.shutdown()


# Seatbelt 怪癖回归：`(deny network-outbound (remote unix-socket))` 对部分端口值也命中 TCP connect（本机实测这些端口在旧规则
# 顺序下全部 EPERM）；代理端口放行排在最后才稳定。无人监听时应得 ECONNREFUSED，只有被 Seatbelt 拒绝才是 EPERM。
@needs_macos
@needs_nested_sandbox_exec
@pytest.mark.parametrize("port", [49954, 49990, 64919, 65221, 65237])
def test_live_seatbelt_route_port_reachable_for_unix_socket_quirk_ports(root, port):
    sandbox = AttemptExecutionSandbox(_spec(root, egress_route=_route(port)))
    if not sandbox.probe().ready:
        pytest.skip("sandbox-exec 不可用")
    code = (f"import socket\ntry:\n    socket.create_connection(('127.0.0.1', {port}), 3).close()\n    print('connected')\n"
            "except OSError as exc:\n    print(exc.errno)")
    result = sandbox.run([sys.executable, "-c", code], timeout=60)
    assert result.stdout.strip().splitlines()[-1] != str(errno.EPERM), result.stderr


@needs_macos
@needs_nested_sandbox_exec
def test_live_broker_down_fails_closed(root):
    allowed, other = _serve(), _serve()
    broker = EgressBroker(upstream=None)
    broker.close()
    try:
        plan = plan_sandbox_egress({"mode": "allowlist", "allow": [f"127.0.0.1:{allowed.server_address[1]}"]},
                                   network_access=True, platform_name="Darwin", broker=broker)
        assert (plan.network_access, plan.route, plan.fact_text) == (False, None, "egress=unavailable:EGRESS_BROKER_CLOSED")
        sandbox = AttemptExecutionSandbox(_spec(root, network_access=plan.network_access, egress_route=plan.route))
        if not sandbox.probe().ready:
            pytest.skip("sandbox-exec 不可用")
        out = _run_client(sandbox, allowed.server_address[1], other.server_address[1])
        assert str(out["allowed"]).startswith("URLError") and out["direct"] == errno.EPERM
    finally:
        allowed.shutdown()
        other.shutdown()


def test_shell_plan_records_fact_and_outcome_notice():
    from types import SimpleNamespace

    from agent_py_agent.agent.tooling.shell import _sandbox_egress_notice, _sandbox_network_plan

    tool = SimpleNamespace(_sandbox_network_access=True, _sandbox_network_egress={"mode": "bogus"})
    plan = _sandbox_network_plan(tool)
    assert not plan.network_access and tool._sandbox_egress_fact == "unavailable:EGRESS_POLICY_INVALID"
    assert "已断网运行" in _sandbox_egress_notice(tool._sandbox_egress_fact)
    untouched = SimpleNamespace(_sandbox_network_access=True)
    assert _sandbox_network_plan(untouched).route is None and untouched._sandbox_egress_fact == ""
    assert "X-My-Agent-Egress" in _sandbox_egress_notice("public_only")


def test_registry_boundary_helpers_fail_closed():
    from agent_py_agent.agent.tooling.registry_invoke import (
        _boundary_network_egress,
        _sandbox_network_egress_record,
    )

    assert _boundary_network_egress({}) is None
    assert _boundary_network_egress({"network_egress": {"mode": "x"}}).mode == "allowlist"
    record = _sandbox_network_egress_record({"network_egress": {"mode": "public_only", "private_grants": ["10.0.0.0/8"]},
                                             "allowed_private_hosts": ["db.lan"]})
    assert record["private_grants"] == ["10.0.0.0/8", "db.lan"]
    assert _sandbox_network_egress_record({}) is None
    assert _sandbox_network_egress_record({"network_egress": "x"}) == {"mode": "invalid"}
