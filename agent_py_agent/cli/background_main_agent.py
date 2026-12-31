
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .common import make_agent

# 空闲时按原一秒粒度检查停止文件和已就绪的唤醒。
_SERVICE_STOP_POLL_SECONDS = 1.0


def add_background_main_agent_subcommands(subparsers) -> None:
    group = subparsers.add_parser(
        "background-main-agent",
        help="本地长期主代理线程、定时汇报和后台唤醒命令",
    )
    sub = group.add_subparsers(dest="background_command")

    _add_message_command(sub)
    _add_bind_task_command(sub)
    _add_observe_command(sub)
    _add_status_command(sub)
    _add_tick_command(sub)
    _add_service_command(sub)


def _add_message_command(sub) -> None:
    message = sub.add_parser("message", help="写入一条本地模拟通道消息")
    message.add_argument("--channel", default="internal", help="通道名，如 internal/feishu/wechat")
    message.add_argument("--conversation-id", required=True, help="通道会话或群/私聊 ID")
    message.add_argument("--user-id", required=True, help="通道内用户 ID")
    message.add_argument("--canonical-user-id", default="", help="跨渠道统一用户 ID；空值使用 --user-id")
    message.add_argument("--content", required=True, help="用户消息正文")
    message.add_argument("--now", type=float, default=None, help="测试用时间戳；不传使用当前时间")
    message.add_argument("--json", action="store_true", help="输出 JSON")
    background = message.add_mutually_exclusive_group()
    background.add_argument("--run-background", action="store_true", dest="run_background", help="写入后立即唤醒主代理")
    background.add_argument("--no-run-background", action="store_false", dest="run_background", help="只写消息，不唤醒")
    message.set_defaults(func=cmd_background_main_agent_message, run_background=False)


def _add_bind_task_command(sub) -> None:
    bind = sub.add_parser("bind-task", help="把 thread 绑定任务并可选创建定时汇报策略")
    bind.add_argument("--thread-id", required=True, help="ConversationThread ID")
    bind.add_argument("--task-id", required=True, help="任务 ID")
    bind.add_argument("--goal", required=True, help="任务目标摘要")
    bind.add_argument("--progress-interval-seconds", type=int, default=0, help="定时汇报间隔；0 表示不创建策略")
    bind.add_argument("--route-channel", default="internal", help="汇报投递通道")
    bind.add_argument("--route-target", default="", help="汇报投递目标；空值使用 thread 的绑定目标")
    bind.add_argument("--now", type=float, default=None, help="测试用时间戳；不传使用当前时间")
    bind.add_argument("--json", action="store_true", help="输出 JSON")
    bind.set_defaults(func=cmd_background_main_agent_bind_task)


def _add_tick_command(sub) -> None:
    tick = sub.add_parser("tick", help="执行一次 due progress policy 检查")
    tick.add_argument("--now", type=float, default=None, help="测试用时间戳；不传使用当前时间")
    tick.add_argument("--json", action="store_true", help="输出 JSON")
    tick.set_defaults(func=cmd_background_main_agent_tick)


def _add_observe_command(sub) -> None:
    observe = sub.add_parser("observe", help="写入子/孙代理 observation，并可选叫醒主代理")
    observe.add_argument("--thread-id", default="", help="ConversationThread ID；可用 --task-id 反查")
    observe.add_argument("--task-id", default="", help="任务 ID；thread-id 为空时用于反查会话")
    observe.add_argument("--event-type", default="observation", help="事件类型，不限定业务枚举")
    observe.add_argument("--summary", required=True, help="事件摘要")
    observe.add_argument("--urgency", default="normal", help="urgent 会创建 wake signal")
    observe.add_argument("--severity", default="", help="严重程度，原样记录")
    observe.add_argument("--source-agent-id", default="", help="上报事件的子/孙代理 ID")
    observe.add_argument("--parent-agent-id", default="", help="上报者的父代理 ID")
    observe.add_argument("--root-task-id", default="", help="整棵任务树根 ID；空值用 task-id")
    observe.add_argument("--evidence-ref", action="append", default=[], help="证据引用，可重复传")
    observe.add_argument("--requires-main-agent", action="store_true", help="下一次 tick 需要主代理判断")
    observe.add_argument("--requires-llm-report", action="store_true", help="需要主代理用 LLM 汇报")
    observe.add_argument("--wake", action="store_true", help="即使 urgency 不是 urgent，也创建 wake signal")
    observe.add_argument("--dedupe-key", default="", help="wake 幂等键")
    observe.add_argument("--now", type=float, default=None, help="测试用时间戳；不传使用当前时间")
    observe.add_argument("--json", action="store_true", help="输出 JSON")
    observe.set_defaults(func=cmd_background_main_agent_observe)


def _add_status_command(sub) -> None:
    status = sub.add_parser("status", help="只读查看长期会话、唤醒队列、协作 case 和代理树")
    status.add_argument("--json", action="store_true", help="输出 JSON")
    status.set_defaults(func=cmd_background_main_agent_status)


def _add_service_command(sub) -> None:
    service = sub.add_parser("service", help="按间隔循环 tick；本地前台运行")
    service.add_argument("--interval", type=float, default=5.0, help="tick 间隔秒数")
    service.add_argument("--max-cycles", type=int, default=0, help="最多循环次数；0 表示持续运行")
    service.add_argument("--stop-file", default="", help="存在该文件时停止循环")
    service.add_argument("--json", action="store_true", help="输出 JSON")
    service.set_defaults(func=cmd_background_main_agent_service)


def cmd_background_main_agent_message(args) -> int:
    from ..agent.conversation import (
        BackgroundMainAgentRuntime,
        ChannelMessageRuntime,
        FakeDeliveryService,
    )

    agent = make_agent(args)
    channels = FakeDeliveryService()
    runtime = BackgroundMainAgentRuntime(
        agent=agent,
        store=agent.conversation_store,
        channels=channels,
    )
    receiver = ChannelMessageRuntime(runtime=runtime, store=agent.conversation_store)
    thread = receiver.receive({'channel': str(args.channel), 'channel_conversation_id': str(args.conversation_id), 'channel_user_id': str(args.user_id), 'canonical_user_id': str(args.canonical_user_id or args.user_id), 'content': str(args.content), 'now': _optional_float(args.now), 'run_background': bool(args.run_background)})
    payload = {
        "thread_id": thread.thread_id,
        "canonical_user_id": thread.canonical_user_id,
        "message_count": len(agent.conversation_store.messages.recent(thread.thread_id, limit=0)),
        "ran_background": bool(args.run_background),
    }
    _print_payload(payload, json_output=bool(args.json))
    return 0


def cmd_background_main_agent_bind_task(args) -> int:
    agent = make_agent(args)
    now = _optional_float(args.now)
    if agent.conversation_store.threads.load(str(args.thread_id)) is None:
        print(f"没有这个会话：{args.thread_id}。任务没有绑定；可运行 `my-agent background-main-agent status` 查看会话。")
        return 2
    link = agent.conversation_store.tasks.bind({'thread_id': str(args.thread_id), 'task_id': str(args.task_id), 'goal': str(args.goal), 'now': now})
    policy_id = ""
    interval = int(args.progress_interval_seconds or 0)
    if interval > 0:
        policy = agent.conversation_store.progress.create({'thread_id': str(args.thread_id), 'task_id': str(args.task_id), 'interval_seconds': interval, 'route_channel': str(args.route_channel or "internal"), 'route_target': str(args.route_target or ""), 'now': now})
        policy_id = policy.policy_id
    payload = {
        "thread_id": link.thread_id,
        "task_id": link.task_id,
        "policy_id": policy_id,
    }
    _print_payload(payload, json_output=bool(args.json))
    return 0


def cmd_background_main_agent_tick(args) -> int:
    agent = make_agent(args)
    reports = _run_tick(agent, now=_optional_float(args.now))
    payload = {
        "reports": len(reports),
        "thread_ids": [report.thread_id for report in reports],
        "task_ids": [report.task_id for report in reports],
    }
    if bool(args.json):
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"background-main-agent tick reports={len(reports)}")
    return 0


def cmd_background_main_agent_status(args) -> int:
    from ..agent.agent_core.agent_tree.status import agent_tree_status_payload

    agent = make_agent(args)
    store = agent.conversation_store
    threads = store.threads.list(limit=0)
    task_links = [link for thread in threads for link in store.tasks.list(thread.thread_id)]
    pending_wakes = store.wakes.pending(limit=0)
    unhandled = store.observations.unhandled_requiring_main(limit=0)
    policies = store.progress.list()
    payload = {
        "ok": True,
        "schema_version": "background_main_agent_status.v1",
        "thread_count": len(threads),
        "bound_task_count": len(task_links),
        "pending_wake_count": len(pending_wakes),
        "unhandled_observation_count": len(unhandled),
        "progress_policy_count": len(policies),
        "threads": [_thread_status_row(store, thread) for thread in threads[-20:]],
        "pending_wakes": [item.to_dict() for item in pending_wakes[-20:]],
        "unhandled_observations": [item.to_dict() for item in unhandled[-20:]],
        "progress_policies": [item.to_dict() for item in policies[-20:]],
        "collaboration": agent.collaboration_store.overview(),
        "agent_tree": agent_tree_status_payload(agent, {}),
    }
    _print_payload(payload, json_output=bool(args.json), text_renderer=_render_status_text)
    return 0


def cmd_background_main_agent_observe(args) -> int:
    agent = make_agent(args)
    store = agent.conversation_store
    task_id = str(getattr(args, "task_id", "") or "").strip()
    thread_id = _thread_id_for_observe(store, args, task_id)
    if not thread_id:
        _print_payload(
            {"ok": False, "error": "thread_required", "message": "thread-id or bound task-id is required"},
            json_output=bool(args.json),
        )
        return 2
    observation = _append_cli_observation(store, args, thread_id, task_id)
    wake_signal_id = _maybe_raise_cli_wake_signal(store, args, thread_id, observation)
    _print_payload(_observe_payload(thread_id, task_id, observation, wake_signal_id), json_output=bool(args.json))
    return 0


def _thread_id_for_observe(store, args, task_id: str) -> str:
    thread_id = str(getattr(args, "thread_id", "") or "").strip()
    if thread_id or not task_id:
        return thread_id
    thread = store.tasks.thread_for(task_id)
    return thread.thread_id if thread is not None else ""


def _append_cli_observation(store, args, thread_id: str, task_id: str):
    return store.observations.append({'thread_id': thread_id, 'event_type': str(getattr(args, "event_type", "") or "observation"), 'summary': str(args.summary), 'urgency': str(getattr(args, "urgency", "") or "normal"), 'severity': str(getattr(args, "severity", "") or ""), 'source_agent_id': str(getattr(args, "source_agent_id", "") or ""), 'parent_agent_id': str(getattr(args, "parent_agent_id", "") or ""), 'root_task_id': str(getattr(args, "root_task_id", "") or task_id), 'evidence_refs': list(getattr(args, "evidence_ref", []) or []), 'requires_main_agent': bool(getattr(args, "requires_main_agent", False)), 'requires_llm_report': bool(getattr(args, "requires_llm_report", False)), 'now': _optional_float(getattr(args, "now", None))})


def _maybe_raise_cli_wake_signal(store, args, thread_id: str, observation) -> str:
    urgency = str(getattr(args, "urgency", "") or "").lower()
    if not bool(getattr(args, "wake", False)) and urgency != "urgent":
        return ""
    signal = store.wakes.raise_signal({'thread_id': thread_id, 'observation': observation, 'urgency': str(getattr(args, "urgency", "") or "urgent"), 'reason': str(getattr(args, "event_type", "") or "observation"), 'dedupe_key': str(getattr(args, "dedupe_key", "") or ""), 'now': _optional_float(getattr(args, "now", None))})
    return signal.wake_signal_id


def _observe_payload(thread_id: str, task_id: str, observation, wake_signal_id: str) -> dict[str, Any]:
    return {
        "ok": True,
        "thread_id": thread_id,
        "task_id": task_id,
        "observation_id": observation.observation_id,
        "wake_signal_id": wake_signal_id,
    }


def cmd_background_main_agent_service(args) -> int:
    agent = make_agent(args)
    scheduler = _make_background_scheduler(agent)
    interval = max(0.0, float(args.interval or 0.0))
    max_cycles = max(0, int(args.max_cycles or 0))
    stop_file = Path(args.stop_file).expanduser() if str(args.stop_file or "").strip() else None
    cycle = 0
    total_reports = 0
    while max_cycles == 0 or cycle < max_cycles:
        if stop_file is not None and stop_file.exists():
            break
        cycle += 1
        reports = scheduler.tick()
        total_reports += len(reports)
        if max_cycles and cycle >= max_cycles:
            break
        wait_interval = interval
        if not interval and not max_cycles and not reports:
            wait_interval = _SERVICE_STOP_POLL_SECONDS
        if wait_interval > 0:
            _wait_for_service_interval(
                scheduler, interval=wait_interval, stop_file=stop_file, made_progress=bool(reports),
            )
    payload = {"cycles": cycle, "reports": total_reports}
    if bool(args.json):
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"background-main-agent service cycles={cycle} reports={total_reports}")
    return 0


def _thread_status_row(store, thread) -> dict[str, Any]:
    return {
        "thread_id": thread.thread_id,
        "canonical_user_id": thread.canonical_user_id,
        "title": thread.title,
        "active_task_count": len(thread.active_task_ids),
        "message_count": len(store.messages.recent(thread.thread_id, limit=0)),
        "observation_count": len(store.observations.recent(thread.thread_id, limit=0)),
        "bindings": [item.to_dict() for item in thread.channel_bindings],
        "tasks": [item.to_dict() for item in store.tasks.list(thread.thread_id)],
    }


def _render_status_text(payload: dict[str, Any]) -> str:
    return (
        "background-main-agent status "
        f"threads={payload.get('thread_count', 0)} "
        f"tasks={payload.get('bound_task_count', 0)} "
        f"pending_wakes={payload.get('pending_wake_count', 0)} "
        f"observations={payload.get('unhandled_observation_count', 0)} "
        f"policies={payload.get('progress_policy_count', 0)} "
        f"collaboration_cases={_dict(payload.get('collaboration')).get('case_count', 0)}"
    )


def _run_tick(agent: object, *, now: float | None = None):
    return _make_background_scheduler(agent).tick(now=now)


def _make_background_scheduler(agent: object):
    from ..agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
        FakeDeliveryService,
    )

    channels = FakeDeliveryService()
    runtime = BackgroundMainAgentRuntime(
        agent=agent,
        store=agent.conversation_store,
        channels=channels,
    )
    return BackgroundMainAgentScheduler({'runtime': runtime, 'store': agent.conversation_store})


def _wait_for_service_interval(
    scheduler, *, interval: float, stop_file: Path | None = None, made_progress: bool,
) -> str:
    deadline = time.monotonic() + max(0.0, interval)
    check_ready = made_progress
    while True:
        if stop_file is not None and stop_file.exists():
            return "stop_file"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "interval_elapsed"
        if check_ready and scheduler.has_ready_wake(now=time.time()):
            return "wake_signal"
        # 空拍至少休眠一次，避免暂不能执行的信号立即触发下一轮全量 tick。
        time.sleep(min(_SERVICE_STOP_POLL_SECONDS, remaining))
        check_ready = True


def _print_payload(payload: dict[str, Any], *, json_output: bool, text_renderer=None) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return
    if text_renderer is not None:
        print(text_renderer(payload))
        return
    print(" ".join(f"{key}={value}" for key, value in payload.items()))


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return float(text)


__all__ = [
    "add_background_main_agent_subcommands",
    "cmd_background_main_agent_bind_task",
    "cmd_background_main_agent_message",
    "cmd_background_main_agent_observe",
    "cmd_background_main_agent_service",
    "cmd_background_main_agent_status",
    "cmd_background_main_agent_tick",
]
