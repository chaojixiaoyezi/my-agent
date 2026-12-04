"""在隔离真实库上检查 Gateway 维护回执、IM 账本与双渠道 /status。

用 STAGE12_PARITY_CASE 指定实验记录 JSON。记录提供 home、config、
tui_conversation_id、feishu_user_id、feishu_conversation_id、maintenance_after、
storage_lanes，以及在相同数据上采集的 tui_verbose 和 feishu_verbose。可分别
对真实克隆和放大克隆运行。真实客户端还要求 gateway_launch 指向实验启动器
在独立分配回环端口、生成专用部署凭据并启动进程后保存的 0600 JSON。
该记录与实验配置同目录，含 home、config、port、process_identity 和
token_sha256（仅摘要）。只接受可用 lsof 核实监听归属的本机实验。
飞书检查从通道管理器的宿主 HTTP 入口开始。平台事件和回复另由实验环境采证。
"""

import json
import os
import re
import shutil
import subprocess
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from urllib.request import getproxies, proxy_bypass
from uuid import uuid4

import pytest

from agent_py_agent.agent.adapter.manager import ChannelManager, configure_gateway_client
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.agent.conversation.agent_activity import open_readonly_subagent_activity
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.im_task_status import snapshot_im_task_status
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    authenticated_control_store,
)
from agent_py_agent.agent.gateway_parts.daemon_metadata import (
    complete_process_identity,
    process_identity_is_live,
)
from agent_py_agent.agent.settings import load_config
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.cli.chat_parts.control_runtime import (
    ChatControlExecution,
    ChatControlState,
    execute_chat_control,
)


@pytest.fixture(scope="module")
def parity_case():
    case_file = os.environ.get("STAGE12_PARITY_CASE")
    if not case_file:
        pytest.skip("需要 STAGE12_PARITY_CASE 指向已运行 Gateway 的隔离真实生产克隆")
    case = json.loads(Path(case_file).read_text(encoding="utf-8"))
    root = Path(case["home"]).resolve(strict=True)
    live = (Path.home() / ".my-agent").resolve()
    assert root.is_relative_to(Path("/private/tmp")), "仅连接 /private/tmp 下实验克隆"
    assert not root.is_relative_to(live), "禁止连接生产数据根"
    config = load_config(case["config"])
    assert config.my_agent_home and Path(config.my_agent_home).resolve() == root, "Gateway 配置须绑定该实验克隆"
    return case, root, config


def _owner_home(root, identity):
    return home_paths_with_owner(home_paths(root), resolve_owner_home(root, identity))


def _feishu_owner(case):
    return OwnerIdentity.provider_user("feishu", case["feishu_user_id"])


def _verify_gateway_endpoint(case, root, config, gateway_root):
    launch_path = Path(case["gateway_launch"]).resolve(strict=True)
    lab = launch_path.parent
    config_path = Path(case["config"]).resolve(strict=True)
    assert root != lab and root.is_relative_to(lab), "实验启动记录须与真实克隆位于同一隔离目录"
    assert config_path.parent == lab, "实验配置须独立存放在隔离目录"
    assert launch_path.stat().st_mode & 0o077 == 0, "实验启动记录须为私有文件"
    launch = json.loads(launch_path.read_text(encoding="utf-8"))
    assert (Path(launch["home"]).resolve() == root
            and Path(launch["config"]).resolve() == config_path), "启动记录的数据根或配置不符"
    port = launch["port"]
    assert type(port) is int and 1024 <= port <= 65535 and port != 8420
    assert config.gateway_port == port and config.gateway_bind_host == "127.0.0.1", "连接须使用独立回环端口"
    assert not getproxies().get("http") or proxy_bypass("127.0.0.1"), "回环连接不得通过 HTTP 代理"
    token = config.gateway_auth_token
    valid_token = not config.gateway_edge_identity_required and re.fullmatch(r"[0-9a-f]{64}", token) is not None
    assert valid_token, "须使用实验专用部署凭据"
    matching_token = compare_digest(sha256(token.encode()).hexdigest(), launch["token_sha256"])
    assert matching_token, "实验凭据与启动记录不符"

    marker = (gateway_root / "gateway_state.json").resolve(strict=True)
    assert marker.is_relative_to(root), "Gateway 状态文件须位于实验克隆"
    state = json.loads(marker.read_text(encoding="utf-8"))
    identity = complete_process_identity(launch["process_identity"])
    assert identity is not None and state["process_identity"] == identity, "Gateway 进程身份与启动记录不符"
    pid = identity["pid"]
    assert (state["status"] == "running" and state["pid"] == pid and state["http_port"] == port
            and state["http_bind_host"] == "127.0.0.1"
            and Path(state["config_path"]).resolve() == config_path), "Gateway 就绪记录与实验启动不符"

    lsof = shutil.which("lsof")
    assert lsof and process_identity_is_live(identity) is True, "无法核实实验 Gateway 活进程"
    listen = subprocess.run(
        [lsof, "-nP", "-a", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    endpoints = [line for line in listen.stdout.splitlines() if line.startswith(("p", "n"))]
    assert listen.returncode == 0 and endpoints == [f"p{pid}", f"n127.0.0.1:{port}"], "监听者并非本轮实验 Gateway"
    cwd = subprocess.run(
        [lsof, "-nP", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    roots = [Path(line[1:]).resolve() for line in cwd.stdout.splitlines() if line.startswith("n")]
    assert cwd.returncode == 0 and len(roots) == 1 and roots[0].is_relative_to(lab), "监听进程未从实验目录启动"
    assert process_identity_is_live(identity) is True, "实验 Gateway 进程已更换"


def _assert_lane_progress(label, lane, report):
    assert not report.get("deferred_reason"), f"{label} 通道 {lane} 已延期"
    assert not report.get("errors"), f"{label} 通道 {lane} 存在处理错误"
    items = report.get("items")
    assert type(items) is int and items > 0, f"{label} 通道 {lane} 尚无正向处理计量"


def test_owner_storage_receipts_cover_both_real_owners(parity_case):
    case, root, _ = parity_case
    expected_lanes = set(case["storage_lanes"])
    assert expected_lanes, "实验记录须列明两侧都应实际推进的存储通道"
    for label, identity in (("TUI", OwnerIdentity.local_main()), ("飞书", _feishu_owner(case))):
        home = _owner_home(root, identity)
        marker = home.owner_home_dir / "data" / "maintenance.json"
        assert marker.is_file(), f"{label} 缺少 Gateway 写入的规范 owner 维护回执"
        receipt = json.loads(marker.read_text(encoding="utf-8"))
        assert receipt["schema_version"] == "owner-maintenance.v1"
        assert receipt["last_attempt_at"] >= case["maintenance_after"], f"{label} 回执早于本轮实验"
        assert receipt["apply_outcome"] == "applied", f"{label} 留存维护未应用"
        storage = receipt["storage_maintenance"]
        assert receipt["retention_decision_epoch"] <= storage["maintenance_epoch"] <= receipt["maintenance_epoch"]
        missing = expected_lanes - storage["lane_reports"].keys()
        assert not missing, f"{label} 本轮维护回执缺少通道 {sorted(missing)}"
        for lane in sorted(expected_lanes):
            _assert_lane_progress(label, lane, storage["lane_reports"][lane])


def test_readonly_im_status_uses_real_scoped_thread_and_task_ledger(parity_case):
    case, root, config = parity_case
    for channel, actor, conversation, identity in (
        ("chat", "local-agent", case["tui_conversation_id"], OwnerIdentity.local_main()),
        ("feishu", case["feishu_user_id"], case["feishu_conversation_id"], _feishu_owner(case)),
    ):
        scope = GatewayControlScope(actor, channel, conversation, resolved_owner=identity)
        home = _owner_home(root, identity)
        store = authenticated_control_store(config, root, identity)
        thread = store.threads.resolve(
            channel=channel, channel_user_id=actor, channel_conversation_id=conversation,
        )
        assert thread is not None and thread.owner_id == home.owner_id, f"{channel} 实验会话缺失或 owner 不符"
        path_config = config if channel == "chat" else None
        workspace = runtime_paths_for_agent(path_config, home.owner_home_dir, home)["subagent_workspace"]
        subagents = open_readonly_subagent_activity(workspace)
        facts = snapshot_im_task_status(home, config, store, subagents, thread, scope)
        if channel == "chat":
            assert not facts, "TUI 不投影飞书专有字段"
            continue
        assert type(facts.get("route_mode")) is bool, "飞书会话缺少可信派发设置"
        if facts.get("task_counts_available") is False:
            assert facts["error_code"] == "IM_STATUS_TASKS_PAGE_LIMIT"
            assert {"queued", "running", "waiting_input"}.isdisjoint(facts)
        else:
            assert all(type(facts.get(key)) is int for key in ("queued", "running", "waiting_input"))


def test_real_clients_roundtrip_preserves_status_presentation(parity_case):
    case, root, config = parity_case
    home = _owner_home(root, OwnerIdentity.local_main())
    gateway_root = runtime_paths_for_agent(config, home.owner_home_dir, home)["gateway_workspace"].resolve()
    assert gateway_root.is_relative_to(root), "实验 Gateway 目录必须位于克隆数据根"
    _verify_gateway_endpoint(case, root, config, gateway_root)
    agent = GatewayChatClientAgent(None, config, home.owner_home_dir, [home.owner_home_dir], home)

    tui = execute_chat_control(
        ChatControlExecution(
            agent=agent, use_gateway=True, tui_streaming=True,
            state=ChatControlState(False, 0, "", 0.0, case["tui_conversation_id"]),
        ),
        parse_conversation_control("/status"),
    )
    assert tui.ok, f"TUI /status 失败，原因码 {tui.error_code}"
    assert tui.status is not None
    assert tui.status.user_role == "管理员"
    assert tui.status.permission_mode.startswith("审批 ")
    assert tui.status.verbose_level == case["tui_verbose"]
    assert not tui.status.im_task_status

    _verify_gateway_endpoint(case, root, config, gateway_root)
    manager = ChannelManager(config.gateway_port)
    configure_gateway_client(manager, agent)
    feishu = manager._submit_gateway_ask(IncomingMessage(
        channel="feishu", user_id=case["feishu_user_id"], content="/status",
        message_id=f"stage12-parity-{uuid4().hex}", conversation_id=case["feishu_conversation_id"],
        metadata={"feishu_chat_type": "p2p", "feishu_chat_id": case["feishu_conversation_id"]},
    ))
    assert feishu.ok and feishu.kind == "status" and feishu.status == "control"
    assert feishu.disposition == "system_command"
    lines = feishu.message.splitlines()
    assert "用户身份：普通用户" in lines
    assert any(line.startswith("执行权限：审批 ") for line in lines)
    assert f"过程显示：{case['feishu_verbose']}" in lines
    assert any(line.startswith("主控路由：") for line in lines)
    assert any(line.startswith("独立后台任务：") for line in lines)


def test_parity_endpoint_needs_live_listener_and_fixture_credential(tmp_path, monkeypatch):
    """只验证防误连门，回环 socket 不接收任何状态或身份请求。"""
    import secrets
    import socket
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    if shutil.which("lsof") is None:
        pytest.skip("本机缺少用于实测监听归属的 lsof")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    root = tmp_path / "clone"
    root.mkdir()
    cfg_path = tmp_path / "gateway.yaml"
    cfg_path.touch()
    launch_path = tmp_path / "launch.json"
    marker = root / "gateway_state.json"
    token = secrets.token_hex(32)
    case = {"config": str(cfg_path), "gateway_launch": str(launch_path)}
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        config = SimpleNamespace(
            gateway_port=port, gateway_bind_host="127.0.0.1",
            gateway_auth_token=token, gateway_edge_identity_required=False,
        )
        launch = {"home": str(root), "config": str(cfg_path), "port": port,
                  "token_sha256": sha256(token.encode()).hexdigest()}
        state = {"status": "running", "config_path": str(cfg_path), "http_port": port,
                 "http_bind_host": "127.0.0.1"}

        def record(identity):
            launch_path.write_text(json.dumps({**launch, "process_identity": identity}), encoding="utf-8")
            launch_path.chmod(0o600)
            marker.write_text(json.dumps({**state, "process_identity": identity, "pid": identity["pid"]}),
                              encoding="utf-8")

        record(build_process_identity())
        _verify_gateway_endpoint(case, root, config, root)
        config.gateway_auth_token = secrets.token_hex(32)
        with pytest.raises(AssertionError, match="实验凭据与启动记录不符"):
            _verify_gateway_endpoint(case, root, config, root)
        config.gateway_auth_token = token

        # 复制的就绪记录与启动档都声称另一个活进程持有此端口，实际所有者仍是本测试。
        record(build_process_identity(os.getppid()))
        with pytest.raises(AssertionError, match="监听者并非本轮实验 Gateway"):
            _verify_gateway_endpoint(case, root, config, root)


@pytest.mark.parametrize(("report", "reason"), [
    ({"items": 4, "deferred_reason": "busy"}, "已延期"),
    ({"items": 0, "complete": True}, "尚无正向处理计量"),
    ({"items": 4, "errors": [{"code": "READ_FAILED"}]}, "存在处理错误"),
])
def test_parity_lane_guard_requires_positive_unblocked_progress(report, reason):
    with pytest.raises(AssertionError, match=reason):
        _assert_lane_progress("飞书", "runtime_history", report)
    _assert_lane_progress("TUI", "runtime_history", {"items": 4, "complete": False})
