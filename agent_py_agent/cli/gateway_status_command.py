"""`my-agent gateway status` 的轻量入口（RF-W6）。

只读 pid/state/heartbeat 快照与配置目标；不导入 Gateway 服务端模块（gateway_process、gateway_loops、
认证中间件、HTTP 服务、重启交接），状态查询不再为加载服务端栈付出启动开销。
"""

from __future__ import annotations

import json

from ..agent.gateway_parts.paths import gateway_paths
from .common import make_agent, make_lightweight_cli_agent_context


# LLM: status仅用轻上下文，分别展示配置和state拓扑，未知保持unknown，不改变原存活/就绪判据或构造业务Agent。
# 函数用途: 查看Gateway运行事实与配置目标，避免把改YAML说成运行拓扑已切换。
def cmd_gateway_status(args) -> int:
    return run_gateway_status(args, context_factory=make_lightweight_cli_agent_context,
                              agent_factory=make_agent, paths_for=gateway_paths)


# LLM: 输出逐字节沿用原 gateway_process.cmd_gateway_status；依赖由调用方注入，gateway_process 的兼容入口
#   传自己模块里的同名绑定，原有对 gateway_process 的替换（测试或嵌入方）照常生效。
# 函数用途: 按注入的轻上下文、Agent 工厂与路径函数打印 Gateway 状态。
def run_gateway_status(args, *, context_factory, agent_factory, paths_for) -> int:
    from .local_status_snapshot import read_gateway_status_counts, read_gateway_status_snapshot

    args._defer_mcp_connect = True
    agent = context_factory(args, factory=agent_factory)
    paths = paths_for(agent)
    snapshot = read_gateway_status_snapshot(paths)
    pid = snapshot.running.pid
    stopped = pid is None and "gateway_pid" not in snapshot.coverage
    # 仅在没有可验证的存活记录时展示历史快照，且显式标记旧 running。
    state = snapshot.raw_state if stopped else snapshot.state
    heartbeat = snapshot.raw_heartbeat if stopped else snapshot.heartbeat
    state_status = _gateway_state_status_for_display(not stopped, state) if state else snapshot.phase
    observed_pid = pid if pid is not None else snapshot.record.get("pid", "none")
    status = "stopped" if stopped else snapshot.phase
    print(f"gateway status={status} pid={observed_pid} state={state_status}")
    print(f"  workspace={paths.root}")
    configured = getattr(agent.config, "gateway_worker_process_count", None)
    current_state = snapshot.state if pid is not None else {}
    observed = current_state.get("worker_count", 0 if current_state and "c_run_id" not in current_state else None)
    print("  拓扑=" + json.dumps({
        "configured_worker_process_count": configured if type(configured) is int and configured >= 0 else None,
        "observed_state_worker_count": observed if type(observed) is int and observed >= 0 else None,
    }, ensure_ascii=False))
    if snapshot.state_error:
        print("  state_load_error=" + json.dumps(snapshot.state_error, ensure_ascii=False, sort_keys=True))
    http_port = getattr(agent.config, "gateway_port", 0)
    if http_port > 0:
        print(f"  http_port={http_port}")

    if pid is not None:
        counts, _ = read_gateway_status_counts(paths, snapshot.coverage, active_only=True)
        print(f"  inbox={counts['pending'] if counts['pending'] is not None else 'unknown'} "
              f"processing={counts['processing'] if counts['processing'] is not None else 'unknown'}")
        print(f"  pid_file={paths.pid}")
        print(f"  state_file={paths.state}")

    if state:
        print(f"  status_detail={json.dumps(_gateway_state_detail_for_display(not stopped, state), ensure_ascii=False)}")
    if heartbeat:
        print(f"  last_heartbeat={heartbeat.get('updated_at', 'none')}")
        print(f"  last_status={_gateway_state_status_for_display(not stopped, heartbeat)}")
    if snapshot.heartbeat_error:
        print("  heartbeat_load_error=" + json.dumps(snapshot.heartbeat_error, ensure_ascii=False, sort_keys=True))
    if snapshot.coverage:
        print("  coverage=" + json.dumps(snapshot.coverage, ensure_ascii=False, sort_keys=True))
    return 0


def _gateway_state_status_for_display(running: bool, state: dict) -> str:
    status = str(state.get("status") or "unknown")
    if not running and status == "running":
        return "stale-running"
    return status


def _gateway_state_detail_for_display(running: bool, state: dict) -> dict:
    detail = dict(state)
    if not running and detail.get("status") == "running":
        detail["stale_state"] = True
        detail["stale_state_reason"] = "gateway_generation_not_observed"
    return detail


__all__ = ["cmd_gateway_status", "run_gateway_status"]
