
from __future__ import annotations

"""Register small CLI command groups.

These commands are thin argparse definitions whose execution lives in their
domain modules. Keeping them together avoids one-file-per-subcommand facades.
"""

import argparse

from ...agent.contracts.memory_vocabulary import DAILY_ACTORS, DAILY_EVENT_TYPES
from ..bootstrap import deferred_cli_handler


def add_bench_model_command(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    bench = subparsers.add_parser("bench-model", help="运行模型速度基准测试或查看已有速度模型")
    bench.add_argument("--show", action="store_true", help="查看已有速度模型，不运行测试")
    bench.add_argument("--profile", help="速度模型文件路径；默认使用 data/model_speed_profile.json")
    bench.set_defaults(func=deferred_cli_handler(".bench_model", "cmd_bench_model"))


def add_guidance_subcommand(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("guidance-send", help="给运行中的主代理/子代理追加一条软提示")
    parser.add_argument("message", help="要追加的自然语言提示")
    parser.add_argument("--run-id", default="", help="目标代理 run_id")
    parser.add_argument("--thread-id", default="", help="目标会话 thread_id")
    parser.add_argument("--task-id", default="", help="目标任务 task_id")
    parser.add_argument("--case-id", default="", help="目标协作 case_id")
    parser.add_argument("--target-type", default="", help="开放目标类型；常见 agent_run/thread/task/case")
    parser.add_argument("--target-id", default="", help="开放目标 id")
    parser.add_argument("--sender", default="cli_user", help="发送者标记")
    parser.add_argument("--priority", default="normal", help="软优先级")
    parser.add_argument("--delivery", default="next_turn", help="投递提示，默认下一轮读取")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.set_defaults(func=deferred_cli_handler(".guidance_commands", "cmd_guidance_send"))


def add_collaboration_subcommands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    group = subparsers.add_parser(
        "collaboration",
        help="查看通用多代理协作 case、请求和证据状态",
    )
    sub = group.add_subparsers(dest="collaboration_command")

    overview_cmd = sub.add_parser("overview", help="查看协作控制面总览和 readiness")
    overview_cmd.add_argument("--json", action="store_true", help="输出 JSON")
    overview_cmd.set_defaults(func=deferred_cli_handler(".collaboration", "cmd_collaboration_overview"))

    list_cmd = sub.add_parser("list", help="列出协作 case 摘要")
    list_cmd.add_argument("--status", default="", help="可选 case 状态过滤：open 或 closed")
    list_cmd.add_argument("--limit", type=int, default=20, help="最多返回多少条；0 表示不限制")
    list_cmd.add_argument("--json", action="store_true", help="输出 JSON")
    list_cmd.set_defaults(func=deferred_cli_handler(".collaboration", "cmd_collaboration_list"))

    status_cmd = sub.add_parser("status", help="查看单个协作 case 详情")
    status_cmd.add_argument("--case-id", required=True, help="协作 case ID")
    status_cmd.add_argument("--json", action="store_true", help="输出 JSON")
    status_cmd.set_defaults(func=deferred_cli_handler(".collaboration", "cmd_collaboration_status"))

    update_request_cmd = sub.add_parser("update-request", help="更新协作请求状态")
    update_request_cmd.add_argument("--case-id", required=True, help="协作 case ID")
    update_request_cmd.add_argument("--request-id", required=True, help="协作请求 ID")
    update_request_cmd.add_argument("--status", required=True, help="请求状态：open/pending/completed/blocked/timeout/declined")
    update_request_cmd.add_argument("--actor-agent-id", default="", help="更新请求状态的代理 ID")
    update_request_cmd.add_argument("--summary", default="", help="请求状态更新摘要")
    update_request_cmd.add_argument("--json", action="store_true", help="输出 JSON")
    update_request_cmd.set_defaults(func=deferred_cli_handler(".collaboration", "cmd_collaboration_update_request"))

    update_status_cmd = sub.add_parser("update-status", help="推进协作 case 状态并记录决策摘要")
    update_status_cmd.add_argument("--case-id", required=True, help="协作 case ID")
    update_status_cmd.add_argument("--status", required=True, help="新状态：open 或 closed")
    update_status_cmd.add_argument("--actor-agent-id", default="", help="执行状态推进的代理 ID")
    update_status_cmd.add_argument("--summary", default="", help="状态推进摘要；closed 状态必须提供")
    update_status_cmd.add_argument("--decision-type", default="", help="可选决策类型")
    update_status_cmd.add_argument("--json", action="store_true", help="输出 JSON")
    update_status_cmd.set_defaults(func=deferred_cli_handler(".collaboration", "cmd_collaboration_update_status"))


def add_operations_subcommands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    audit = subparsers.add_parser("audit-log", help="查询审计日志")
    audit.add_argument("--user", help="按用户 ID 过滤")
    audit.add_argument("--action", help="按动作类型过滤")
    audit.add_argument("--target", help="按目标 ID 过滤")
    audit.add_argument("--target-type", help="按目标类型过滤")
    audit.add_argument("--status", help="按状态过滤（success/denied/error）")
    audit.add_argument("--limit", type=int, default=None, help="最多显示多少条；默认读配置")
    audit.add_argument("--offset", type=int, default=0, help="跳过多少条（用于分页）")
    audit.add_argument("--recent-users", action="store_true", help="显示最近活跃用户")
    audit.add_argument("--summary", action="store_true", help="显示统计摘要")
    audit.add_argument("--cleanup", action="store_true", help="清理旧审计记录")
    audit.add_argument("--days", type=int, default=None, help="清理时保留天数；默认读配置")
    audit.set_defaults(func=deferred_cli_handler(".audit_log_cmd", "cmd_audit_log"))


def add_task_subcommands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    task_show = subparsers.add_parser("task-show", help="显示任务详情")
    task_show.add_argument("task_id", help="任务 ID")
    task_show.set_defaults(func=deferred_cli_handler(".task_commands", "cmd_task_show"))

    task_list = subparsers.add_parser("task-list", help="列出任务列表")
    task_list.add_argument("--user-id", help="按用户 ID 过滤")
    task_list.add_argument("--status", help="按状态过滤，如 PLANNING/RUNNING/DONE")
    task_list.add_argument("--limit", type=int, default=None, help="最多显示多少条；默认读配置")
    task_list.set_defaults(func=deferred_cli_handler(".task_commands", "cmd_task_list"))

    task_abandon = subparsers.add_parser("task-abandon", help="标记任务为 ABANDONED（不再重试）")
    task_abandon.add_argument("task_id", help="任务 ID")
    task_abandon.set_defaults(func=deferred_cli_handler(".task_commands", "cmd_task_abandon"))

    task_pause = subparsers.add_parser("task-pause", help="暂停任务：关闭执行权并停止原执行轮（后续可 resume）")
    task_pause.add_argument("task_id", help="任务 ID")
    task_pause.set_defaults(func=deferred_cli_handler(".task_commands", "cmd_task_pause"))

    task_resume = subparsers.add_parser("task-resume", help="清理确认后把 PAUSED 任务恢复为 PENDING（同一 run）")
    task_resume.add_argument("task_id", help="任务 ID")
    task_resume.set_defaults(func=deferred_cli_handler(".task_commands", "cmd_task_resume"))

    task_search = subparsers.add_parser("task-search", help="模糊搜索匹配的任务")
    task_search.add_argument("query", help="搜索关键词或描述")
    task_search.set_defaults(func=deferred_cli_handler(".task_commands", "cmd_task_search"))


__all__ = [
    "add_bench_model_command",
    "add_collaboration_subcommands",
    "add_guidance_subcommand",
    "add_operations_subcommands",
    "add_task_subcommands",
]


# LLM: 新 CAS 选项默认不提供，既有手动凭据/扫码命令形状与 parser 分派不变。
# 函数用途: 注册飞书接入选项，不执行配置或网络操作。
def add_feishu_subcommands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    feishu = sub.add_parser("feishu", help="飞书接入:扫码自助建应用 / 设凭据并连接")
    feishu_sub = feishu.add_subparsers(dest="feishu_command")
    connect = feishu_sub.add_parser(
        "connect", help="接入飞书:--scan 扫码自动建应用,或 --app-id/--app-secret 直接给凭据"
    )
    connect.add_argument("--scan", action="store_true", help="扫码自助建应用(飞书自动建并回传密钥)")
    connect.add_argument("--app-id", help="直接提供 feishu app_id")
    connect.add_argument("--app-secret", help="直接提供 feishu app_secret")
    connect.add_argument("--expected-revision", help="只在配置 SHA-256 版本仍一致时提交")
    connect.add_argument(
        "--domain", choices=["feishu", "lark"], default="feishu", help="域名:feishu(国内)/lark(国际)"
    )
    connect.add_argument(
        "--secret-file",
        help="同时把凭据写进 systemd 部署用的密钥 env 文件(如 /etc/my-agent/feishu.env)",
    )
    connect.add_argument(
        "--restart", action="store_true", help="写完直接重启 systemd 服务(my-agent-gateway/feishu)连上飞书"
    )
    connect.set_defaults(func=deferred_cli_handler(".feishu_cmd", "cmd_feishu_connect"))


# LLM: Home runtime commands expose only canonical owner paths; Daily filters follow v2 actor/
# event_type fields and never revive the legacy role/kind mirror schema.
# 函数用途: 注册 owner home 状态、保留期、索引、Daily v2 与任务工作区管理员命令。
def add_home_runtime_subcommands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    home_status = sub.add_parser("home-status", help="查看 my-agent 家目录入口文件和关键目录")
    home_status.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    home_status.set_defaults(func=deferred_cli_handler(".home_runtime_commands", "cmd_home_status"))

    home_retention = sub.add_parser("home-retention", help="预览或执行当前 owner home 的 retention 清理")
    home_retention.add_argument("--apply", action="store_true", help="实际删除过期文件；不传时只预览")
    home_retention.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    home_retention.set_defaults(func=deferred_cli_handler(".home_runtime_commands", "cmd_home_retention"))

    home_index_rebuild = sub.add_parser("home-index-rebuild", help="预览或重建 owner/task/run/agent 全局索引")
    home_index_rebuild.add_argument(
        "--apply",
        action="store_true",
        help="用当前权威状态原子替换并压紧索引；不传时只预览",
    )
    home_index_rebuild.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    home_index_rebuild.set_defaults(func=deferred_cli_handler(".home_runtime_commands", "cmd_home_index_rebuild"))

    memory_daily_list = sub.add_parser("memory-daily-list", help="列出 owner 的 Daily v2 经历摘要")
    memory_daily_list.add_argument("query", nargs="?", default="", help="搜索关键词；为空时列出匹配日期的记录")
    memory_daily_list.add_argument("--date", help="只查看某一天，格式 YYYY-MM-DD")
    memory_daily_list.add_argument(
        "--actor",
        choices=sorted(DAILY_ACTORS),
        default="",
        help="按经历主体过滤：user/main_agent/subagent/tool/system",
    )
    memory_daily_list.add_argument(
        "--event-type",
        choices=sorted(DAILY_EVENT_TYPES),
        default="",
        help="按经历类型过滤：conversation/decision/task_progress/tool_result/lesson/todo/summary/warning/error",
    )
    memory_daily_list.add_argument("--limit", type=int, default=None, help="最多显示多少条记录；默认读配置")
    memory_daily_list.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    memory_daily_list.set_defaults(func=deferred_cli_handler(".home_runtime_commands", "cmd_memory_daily_list"))

    task_workspace_list = sub.add_parser("task-workspace-list", help="列出 home tasks 任务目录")
    task_workspace_list.add_argument("query", nargs="?", default="", help="搜索 task_id/run_id/request_id/任务名")
    task_workspace_list.add_argument("--date", help="只查看某一天，格式 YYYY-MM-DD")
    task_workspace_list.add_argument("--limit", type=int, default=None, help="最多显示多少个任务；默认读配置")
    task_workspace_list.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    task_workspace_list.set_defaults(func=deferred_cli_handler(".home_runtime_commands", "cmd_task_workspace_list"))

    stale_attempts = sub.add_parser("runtime-stale-attempts", help="列出（可选结清）没有进程身份、无法自动判死的悬挂运行轮")
    stale_attempts.add_argument("--settle", action="store_true", help="结清无尝试孤儿、确认历史 unknown 运维欠账并回收死进程锁；不确认未知副作用")
    stale_attempts.add_argument("--older-than-days", type=float, default=1.0, help="只结清开始于多少天前的运行轮；默认 1 天，最小 0")
    stale_attempts.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    stale_attempts.set_defaults(func=deferred_cli_handler(".home_runtime_commands", "cmd_runtime_stale_attempts"))
