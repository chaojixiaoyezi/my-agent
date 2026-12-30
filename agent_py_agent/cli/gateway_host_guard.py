"""命令工具不能控制网关寿命，其他托管进程仍按原宿主 PID 防止自停。"""
from __future__ import annotations

import os
import sys

from ..agent.common.process_spawn import AGENT_COMMAND_ENV
from ..agent.gateway_parts.restart_service import HOSTING_GATEWAY_PID_ENV

_REFUSAL = (
    "拒绝执行：这条命令运行在 Gateway（pid={pid}）托管的工具进程里。停止或重启这台 Gateway "
    "会切断正在执行这条命令的对话回合，回合结果将无法确认。用 /model 或 manage_models 修改的模型配置"
    "在下一次请求时直接生效，不需要重启 Gateway。确实需要重启时，管理员会话请改用 restart_gateway 工具"
    "安排安全重启（先排空在跑的回合和工具再换进程，完成后会通知你继续）；其他会话请告诉用户由管理员用 /restart 处理。"
)


def in_agent_command() -> bool:
    return os.environ.get(AGENT_COMMAND_ENV) == "1"


def refuse_gateway_command(*, offline_update: bool = False) -> bool:
    if not in_agent_command():
        return False
    message = ("离线更新需要停服，本次未执行，请管理员在终端运行更新命令。" if offline_update else
               "代理命令不能启停网关，本次未执行，请在管理员主会话调用 restart_gateway 工具安排安全重启。")
    print(message, file=sys.stderr)
    return True


# LLM: 只在 Gateway 服务进程入口调用一次；覆盖从父进程继承的旧值，保证子进程只指向当前托管者。
# 函数用途: 把当前 Gateway 进程号写进自身环境变量，之后它启动的所有子进程都会继承这个托管标记。
def mark_hosting_gateway_process() -> None:
    os.environ[HOSTING_GATEWAY_PID_ENV] = str(os.getpid())


# LLM: 目标进程号取自调用方已确认在运行的 pid 记录；只有与继承的托管进程号完全相等才拒绝，缺失或坏值一律放行。
# 函数用途: 生命周期命令在写停止请求之前调用；返回 True 表示已拒绝并把原因写到 stderr，调用方应以失败码退出。
def refuse_stopping_hosting_gateway(target_pid: int) -> bool:
    try:
        hosting_pid = int(os.environ.get(HOSTING_GATEWAY_PID_ENV, "") or 0)
    except ValueError:
        return False
    if hosting_pid <= 0 or hosting_pid != int(target_pid or 0):
        return False
    print(_REFUSAL.format(pid=hosting_pid), file=sys.stderr)
    return True


__all__ = [
    "HOSTING_GATEWAY_PID_ENV",
    "in_agent_command",
    "mark_hosting_gateway_process",
    "refuse_gateway_command",
    "refuse_stopping_hosting_gateway",
]
