"""在隔离真实库上检查 Gateway 维护回执、IM 账本与双渠道 /status。

用 STAGE12_PARITY_CASE 指定实验记录 JSON。记录提供 home、config、
tui_conversation_id、feishu_user_id、feishu_conversation_id、maintenance_after、
storage_lanes，以及在相同数据上采集的 tui_verbose 和 feishu_verbose。可分别
对真实克隆和放大克隆运行。飞书检查从通道管理器的宿主 HTTP 入口开始。平台事件和回复另由实验环境采证。
"""

import json
import os
from pathlib import Path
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
    state = json.loads((gateway_root / "gateway_state.json").read_text(encoding="utf-8"))
    assert state["status"] == "running"
    assert state["http_port"] == config.gateway_port > 0, "仅连接实验 Gateway 已发表的监听端口"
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
