
# LLM: run 的完成摘要来自结构化结果，退出码只控制进程，不丢失取消或未知状态。
# 模块用途: 执行本地 CLI 命令并在一次性请求外层统一收口计时。
from __future__ import annotations

"""implements timeline, run, memory, local-search, local-doctor, and local-rebuild CLI commands.

给人看的解释：
这个文件只放和'本地状态/记忆/LocalStore'相关的命令。
它会调用 local_doctor 里的诊断规则，也会调用 gateway/subagent 的公开 API 取状态。
"""

import json

from ..agent.agent_core.cli_run_conversation import (
    CliRunConversationPersistenceError,
)
from ..agent.backends import ProviderConfigurationError, ProviderRecoverableError
from .bootstrap import resume_context_override
from .common import format_local_time, int_arg_or_default, make_agent
from .delivery_contracts import delivery_contract_from_file
from .local_repair_commands import (
    cmd_local_doctor as cmd_local_doctor,
)
from .local_repair_commands import (
    cmd_local_rebuild as cmd_local_rebuild,
)
from .models import LocalSearchOptions, TimelineOptions
from .run_output import (
    make_run_chunk_writer,
    print_run_result,
    provider_recoverable_cli_report,
    run_exit_code,
)
from .thinking_spinner import ThinkingSpinner

# timeline 默认最多返回 20 条，--limit 优先
_CLI_TIMELINE_COUNT = 20
# memory list 默认最多返回 20 条，--limit 优先
_CLI_MEMORY_LIST_COUNT = 20
# memory search 默认最多返回 5 条，--limit 优先
_CLI_MEMORY_SEARCH_COUNT = 5
# 本地搜索默认最多返回 5 条，--limit 优先
_CLI_LOCAL_SEARCH_COUNT = 5
# 本地搜索命令结果预览 500 字符
_CLI_LOCAL_SEARCH_PREVIEW_CHARS = 500


def cmd_timeline(args) -> int:

    agent = make_agent(args)
    args.limit = int_arg_or_default(args, "limit", _CLI_TIMELINE_COUNT)
    options = _timeline_options(args)
    items = agent.local_store.timeline(
        limit=options.limit,
        source_type=options.source_type,
        event_type=options.event_type,
    )
    if options.json:
        print(json.dumps([item.__dict__ for item in items], ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    print("MY-AGENT TIMELINE")
    if options.source_type:
        print(f"source_type={options.source_type}")
    if options.event_type:
        print(f"event_type={options.event_type}")
    if not items:
        print("暂无事件。")
        return 0
    for item in items:
        source = f"{item.source_type}/{item.source_id}".strip("/")
        title = item.title or "-"
        print(f"- {format_local_time(item.created_at)} {item.event_type} {source} :: {title}")
        if options.details:
            print("  payload=" + json.dumps(item.payload, ensure_ascii=False, sort_keys=True))
    return 0


# LLM: Public one-shot runs must render typed provider and transcript failures without traceback;
# the command may not continue after an authoritative user-message persistence failure.
# 函数用途: 执行一次 CLI Agent 请求，显示最终结果，并把模型或会话落账故障转成稳定中文退出信息。
def _cmd_run(args, completion_status_ref: list[str]) -> int:
    from ._dispatch import _close_agent_mcp_clients

    agent = make_agent(args)
    try:
        return _run_owned_agent(agent, args, completion_status_ref)
    finally:
        _close_agent_mcp_clients(agent)


def _run_owned_agent(agent, args, completion_status_ref: list[str]) -> int:
    spinner = ThinkingSpinner()
    spinner.start()
    stream_state = {"seen": False, "text": ""}
    on_chunk = make_run_chunk_writer(spinner, stream_state)

    # 2026-08-14 根因3（CLI 自动续跑）: 首轮收口后可续跑族(共享 gate
    # should_continue_task)在进程内自动续跑——同一 task/run/thread 链路,
    # 直到完成/预算耗尽/不可续跑族。base_params 提供 request/run/task 根
    # ID(由 run_params_with_request_id 生成), resume_loop 在其中贯穿契约。
    from ..agent.agent_core.runtime.loop_models import RunParams
    from ..agent.agent_core.runtime.run_params import run_params_with_request_id
    from .resume_loop import run_manual_resume, run_with_resume

    # EXEC-33: run --resume <task> 手动续跑已存在的任务(对照 会话运行时 resume/
    # 轻量运行时 --continue)——非完成收口后任务不再死。
    resume_ref = str(getattr(args, "resume", "") or "").strip()
    if not resume_ref and not str(getattr(args, "prompt", "") or "").strip():
        # prompt 位置参数改为可选(仅 --resume 续跑时可省)——普通 run 缺
        # prompt 必须 fail-closed, 不进会话持久化(那里报错语义更绕)。
        spinner.stop()
        print("my-agent run: 缺少任务 prompt（--resume 续跑已有任务时不需要）")
        return 2
    if resume_ref:
        try:
            outcome = run_manual_resume(
                agent,
                task_ref=resume_ref,
                save=bool(args.save),
                delivery_contract=delivery_contract_from_file(
                    getattr(args, "delivery_contract_file", "")
                ),
                on_chunk=on_chunk,
            )
        except ProviderRecoverableError as exc:
            print(provider_recoverable_cli_report(agent, exc))
            return 2
        except ProviderConfigurationError as exc:
            from ..agent.backends import provider_configuration_report

            print(provider_configuration_report(exc))
            return 2
        except CliRunConversationPersistenceError as exc:
            import traceback as _tb

            _tb.print_exc()
            print("[task_resume] 会话持久化失败", exc)
            return 2
        result = outcome.final_result
        if outcome.status == "unresumable" and outcome.rounds == 0:
            spinner.stop()
            messages = {
                "task_search_incomplete": "任务查找未完成，续跑未启动。请稍后重试或指定本人的任务目录。",
                "task_facts_unreadable": "任务原件不可读或身份不一致，续跑未启动。请核对 task.yaml 和 run_workspace.json。",
                "task_facts_not_found": "未找到该任务，续跑未启动。请核对任务 ID 或本人的任务目录路径。",
            }
            print(f"[task_resume] {outcome.reason}\n{messages[outcome.reason]}")
            return 2
        spinner.stop()
        print_run_result(result, show_prompt=args.show_prompt, streamed_text=str(stream_state["text"]))
        return _run_outcome_exit_code(result, completion_status_ref)
    # 首先生成 request/run/task 根 ID(bind 前必须有非空 request_id),
    # resume_loop 在其中贯穿续跑契约。
    base_params = run_params_with_request_id(
        RunParams(
            inject=args.inject or [],
            prompt_files=args.prompt_file or [],
            source="cli_run",
            task_attributes={},
            recovery_next_actions=_default_run_recovery_next_actions(),
            resume_context=resume_context_override(args),
        )
    )
    try:
        outcome = run_with_resume(
            agent,
            initial_prompt=args.prompt,
            base_params=base_params,
            save=bool(args.save),
            delivery_contract=delivery_contract_from_file(
                getattr(args, "delivery_contract_file", "")
            ),
            on_chunk=on_chunk,
        )
        result = outcome.final_result
    except ProviderRecoverableError as exc:
        print(provider_recoverable_cli_report(agent, exc))
        return 2
    except ProviderConfigurationError as exc:
        from ..agent.backends import provider_configuration_report

        print(provider_configuration_report(exc))
        return 2
    except CliRunConversationPersistenceError as exc:
        print(
            "[cli_run_conversation_persistence]\n"
            f"{exc}\n"
            "本次模型和工具均未执行；请修复 ConversationStore 后使用同一请求重新运行。"
        )
        return 2
    finally:
        spinner.stop()
    print_run_result(result, show_prompt=args.show_prompt, streamed_text=str(stream_state["text"]))
    return _run_outcome_exit_code(result, completion_status_ref)


# LLM: 只依原结果分类；整数 RC 无法区分确认中断、失败与未知，不能作为完成状态。
# 函数用途: 保留结构化请求结论并返回原业务退出码。
def _run_outcome_exit_code(result, completion_status_ref: list[str]) -> int:
    status = str(getattr(result, "runtime_status", "ok") or "ok").strip()
    completion_status_ref[0] = ("completed" if status == "ok" else "interrupted" if status == "interrupted"
                                else "unknown" if status in {"unknown", "blocked", "running", "paused"} else "failed")
    return run_exit_code(result)


# LLM: 一次命令含准备、自动续跑、落账和错误收口；只在外层 finally 打印一次，不让物理重试重置时钟。
# 函数用途: 给一次性 CLI 入口统一显示完成时间与整个逻辑请求耗时。
def cmd_run(args) -> int:
    from .turn_completion import TurnClock, render_completion

    clock = TurnClock("cli-run")
    status = ["failed"]
    try:
        return _cmd_run(args, status)
    except (KeyboardInterrupt, InterruptedError):
        status[0] = "interrupted"
        raise
    finally:
        print("最终状态待确认；没有已确认终态，不显示完成计时。" if status[0] == "unknown"
              else render_completion(clock.finish(status[0])), flush=True)


def _default_run_recovery_next_actions() -> list[str]:
    return [
        "继续当前用户请求的未完成部分；优先推进下一步工作，只有缺事实、引用损坏或需要核验时才读取恢复记录。",
    ]


def cmd_remember(args) -> int:

    agent = make_agent(args)
    rec = agent.remember(args.content, kind=args.kind)
    print(json.dumps(rec.__dict__, ensure_ascii=False, indent=2))
    return 0


def cmd_memory_list(args) -> int:

    agent = make_agent(args)
    limit = int_arg_or_default(args, "limit", _CLI_MEMORY_LIST_COUNT)
    records = agent.memory.all()[-limit:]
    for rec in records:
        print(json.dumps(rec.__dict__, ensure_ascii=False))
    return 0


def cmd_memory_search(args) -> int:

    agent = make_agent(args)
    limit = int_arg_or_default(args, "limit", _CLI_MEMORY_SEARCH_COUNT)
    for rec in agent.recall(args.query, limit):
        print(json.dumps(rec.__dict__, ensure_ascii=False))
    return 0


def cmd_local_store_status(args) -> int:

    agent = make_agent(args)
    print(json.dumps(agent.local_store.stats(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def cmd_local_search(args) -> int:

    agent = make_agent(args)
    args.limit = int_arg_or_default(args, "limit", _CLI_LOCAL_SEARCH_COUNT)
    args.preview_chars = int_arg_or_default(args, "preview_chars", _CLI_LOCAL_SEARCH_PREVIEW_CHARS)
    options = _local_search_options(args)
    hits = agent.local_store.search(
        options.query,
        limit=options.limit,
        source_type=options.source_type,
        visibility=options.visibility,
    )
    for hit in hits:
        payload = hit.__dict__.copy()
        if options.preview_chars >= 0:
            payload["content"] = payload["content"][: options.preview_chars]
        print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_local_index_memory(args) -> int:

    agent = make_agent(args)
    count = agent.memory.index_all()
    print(
        json.dumps(
            {
                "indexed": count,
                "stats": agent.local_store.stats(),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _timeline_options(args) -> TimelineOptions:
    return TimelineOptions(
        limit=int(args.limit or 0),
        source_type=args.source_type,
        event_type=args.event_type,
        json=bool(args.json),
        details=bool(args.details),
    )


def _local_search_options(args) -> LocalSearchOptions:
    return LocalSearchOptions(
        query=args.query,
        limit=int(args.limit or 0),
        source_type=args.source_type,
        visibility=args.visibility,
        preview_chars=int(args.preview_chars),
    )
