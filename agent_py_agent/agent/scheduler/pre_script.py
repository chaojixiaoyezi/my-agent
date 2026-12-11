"""监控的先跑脚本：本轮先由宿主直接运行一个固定脚本，没打印就安静结束，有输出或出错才交给模型。"""
from __future__ import annotations

import json
import re
import time
from contextlib import ExitStack
from copy import copy, deepcopy
from dataclasses import replace
from functools import partial

from .schedule import ScheduleValidationError

_SCRIPT_ID = re.compile(r"[^\s/\\]{1,128}")
_INPUTS_LIMIT = 8192
_STDOUT_LIMIT = 8192
_STDERR_LIMIT = 2048
_STATUSES = frozenset({"started", "quiet", "output", "failed", "interrupted"})


# 函数用途: 规范监控保存的先跑脚本名与输入；空名表示不先跑脚本。
def normalize_pre_script(script_id: object, inputs: object = None) -> dict[str, object]:
    name = str(script_id or "").strip()
    if not name:
        return {}
    if not _SCRIPT_ID.fullmatch(name):
        raise ScheduleValidationError("pre_script 必须是一个固定脚本的名字（不含空白和斜杠，最多 128 字符）")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise ScheduleValidationError("pre_script_inputs 必须是 JSON 对象")
    try:
        encoded = json.dumps(inputs, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ScheduleValidationError("pre_script_inputs 必须是可序列化的 JSON 对象") from exc
    if len(encoded.encode("utf-8")) > _INPUTS_LIMIT:
        raise ScheduleValidationError(f"pre_script_inputs 过大（上限 {_INPUTS_LIMIT} 字节）")
    return {"pre_script": name, "pre_script_inputs": json.loads(encoded)}


# 函数用途: 按更新补丁得到新的先跑脚本字段；补丁未提及时沿用原值，传空名表示取消。
def updated_pre_script(job: dict, patch: dict) -> dict[str, object]:
    if "pre_script" not in patch and "pre_script_inputs" not in patch:
        return normalize_pre_script(job.get("pre_script"), job.get("pre_script_inputs"))
    name = patch["pre_script"] if "pre_script" in patch else job.get("pre_script")
    inputs = patch["pre_script_inputs"] if "pre_script_inputs" in patch else job.get("pre_script_inputs")
    return normalize_pre_script(name, inputs)


def _bounded(text: object, limit: int, *, tail: bool = False) -> str:
    value = str(text or "")
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    cut = raw[-limit:] if tail else raw[:limit]
    note = "…（前面已截断）\n" if tail else "\n…（后面已截断）"
    body = cut.decode("utf-8", errors="ignore")
    return f"{note}{body}" if tail else f"{body}{note}"


# LLM: 只有明确退出码 0、没打印、无错误才算安静；结果形状不明一律交给模型，绝不当成"没新东西"。
# 函数用途: 把 scripts 工具一次 run 的结果折成先跑脚本观察。
def observation_from_result(ok: bool, output: object) -> dict[str, object]:
    data: dict = {}
    if isinstance(output, dict):
        data = output
    elif isinstance(output, str) and output.strip():
        try:
            loaded = json.loads(output)
        except ValueError:
            loaded = None
        data = loaded if isinstance(loaded, dict) else ({"stdout": output} if ok else {"error_message": output})
    nested = data.get("result") if isinstance(data.get("result"), dict) else {}
    merged = {**nested, **{key: value for key, value in data.items() if key != "result"}}
    stdout = str(merged.get("stdout") or merged.get("stdout_preview") or "")
    if not stdout.strip() and isinstance(merged.get("output_data"), dict) and merged["output_data"]:
        stdout = json.dumps(merged["output_data"], ensure_ascii=False)
    stderr = str(merged.get("stderr") or merged.get("stderr_tail") or merged.get("stderr_preview") or "")
    exit_code = merged.get("exit_code", merged.get("returncode"))
    exit_code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
    error_code = str(merged.get("error_code") or "")
    error_message = str(merged.get("error_message") or merged.get("error") or "")
    failed = (not ok) or merged.get("ok") is False or bool(error_code) or (exit_code is not None and exit_code != 0)
    if failed:
        status = "failed"
    elif exit_code == 0 and not stdout.strip() and not error_message:
        status = "quiet"
    else:
        status = "output"
    return {
        "status": status,
        "exit_code": exit_code,
        "stdout": _bounded(stdout, _STDOUT_LIMIT),
        "stderr_tail": _bounded(stderr, _STDERR_LIMIT, tail=True),
        "error_code": error_code[:120],
        "error_message": _bounded(error_message, 1024),
        "observed_at": time.time(),
    }


# 函数用途: 生成交给模型的先跑脚本结果段；失败时要求先排查、修不了再问用户。
def pre_script_block(script_id: str, observation: dict) -> str:
    status = observation.get("status")
    if status == "interrupted":
        return (
            f"\n\n[先跑脚本 {script_id} 的结果]\n"
            "上一次运行中途中断，结果未知，系统没有自动重跑。"
            "先查看脚本的数据目录或目标系统，确认做到了哪一步，再决定要不要补做；不要直接重跑会产生副作用的步骤。"
        )
    lines = [f"\n\n[先跑脚本 {script_id} 的结果]"]
    if observation.get("exit_code") is not None:
        lines.append(f"退出码：{observation['exit_code']}")
    if observation.get("error_code"):
        lines.append(f"错误：{observation['error_code']} {observation.get('error_message') or ''}".rstrip())
    elif observation.get("error_message"):
        lines.append(f"错误：{observation['error_message']}")
    if observation.get("stdout"):
        lines.append("输出：\n" + str(observation["stdout"]))
    if observation.get("stderr_tail"):
        lines.append("错误输出（末尾）：\n" + str(observation["stderr_tail"]))
    if status == "failed":
        lines.append(
            "脚本出错了。先根据上面的报错排查原因（接口变了、密码改了、数据拿不全等），能修就修好并用 scripts save 重新保存；"
            "修不了就告诉用户需要他决定或提供什么。"
        )
    else:
        lines.append("请按上面监控的说明处理这段输出。")
    return "\n".join(lines)


# 函数用途: 把先跑脚本结果追加到本轮模型提示；与失败排查上下文同一注入方式。
def inject_pre_script_context(kwargs: dict, run: dict, observation: dict) -> dict:
    block = pre_script_block(str(run.get("pre_script") or ""), observation)
    updated = dict(kwargs)
    wake = updated.get("wake_signal")
    if isinstance(wake, dict):
        metadata = dict(wake.get("metadata") or {})
        base = str(metadata.get("scheduler_prompt") or run.get("prompt") or "").strip()
        metadata["scheduler_prompt"] = f"{base}{block}".strip()
        updated["wake_signal"] = {**wake, "metadata": metadata}
    elif hasattr(wake, "metadata") and isinstance(wake.metadata, dict):
        metadata = dict(wake.metadata)
        base = str(metadata.get("scheduler_prompt") or run.get("prompt") or "").strip()
        metadata["scheduler_prompt"] = f"{base}{block}".strip()
        updated["wake_signal"] = replace(wake, metadata=metadata)
    return updated


# 函数用途: 以宿主身份经正常 scripts 工具入口跑一次先跑脚本（始终用最新代码，凭据只用监控绑定的系统）。
def _execute_pre_script_tool(agent, params, arguments):
    from ..agent_core._tool_loop_service import _record_tool_call
    from ..agent_core.host_turn_scope import host_turn_scope
    from ..agent_core.tool_call_runtime import ToolCallRuntimeRequest, execute_traced_tool_call
    from ..agent_core.tool_loop.round_execution import ToolCallExecuteParams, ToolCallRecordParams
    from ..agent_core.tool_only_execution import _tool_only_params
    from ..common.cancellation import CancellationToken
    from ..concurrency.interrupt import is_interrupted, register_interrupt_callback
    from ..tooling.runtime_contracts import ToolCall
    from ..workflows.datasource_runtime import bind_asset_im_notifier

    name = "scripts"
    cancellation = CancellationToken(_external_check=is_interrupted)
    with host_turn_scope(agent, params.root_user_prompt, params, reason="host_tool_work", tool_rounds=1) as turn:
        bound = turn.params
        with register_interrupt_callback(cancellation.cancel), ExitStack() as scope:
            if is_interrupted():
                raise InterruptedError("先跑脚本已中断")
            snapshot = agent.tools.runtime_snapshot(allowed_tools=[name], run_id=bound.run_id)
            runtime = snapshot.runtime(name)
            if runtime is None:
                return False, {"error_code": "SCHEDULER_PRE_SCRIPT_UNAVAILABLE",
                               "error_message": "固定脚本工具当前不可用，先跑脚本未运行。"}
            tool = copy(runtime.handler)
            # 先跑脚本的结果只交给本轮；不能按当前会话另发资产通知。
            tool.im_notifier = None
            scope.enter_context(bind_asset_im_notifier(tool.owner_home, lambda _notice: "suppressed"))
            snapshot = replace(snapshot, runtimes=tuple(
                replace(item, handler=tool) if item.model_spec.name == name else item for item in snapshot.runtimes))
            call = ToolCall(call_id=f"host-pre-script-{params.request_id}", tool_name=name, arguments=arguments,
                            source_protocol="text", schema_hash=runtime.model_spec.schema_hash,
                            run_id=bound.run_id, turn_id=bound.request_id, attempt_id=bound.attempt_id)
            loop = _tool_only_params(bound, snapshot, cancellation, name)
            outputs: list = []
            execution = execute_traced_tool_call(ToolCallRuntimeRequest(
                agent, ToolCallExecuteParams(loop, 1, 1, call, actor="host"), call, outputs.append))
            _record_tool_call(agent, ToolCallRecordParams(loop, 1, 1, execution.call, execution.result,
                                                          execution_states=execution.states, actor="host"))
            if is_interrupted():
                raise InterruptedError("先跑脚本已中断")
            turn.runtime_status = "ok" if execution.result.ok else "failed"
            result = execution.result
            output = getattr(result, "output", None)
            envelope = getattr(result, "result_envelope", None)
            if isinstance(envelope, dict) and not isinstance(output, dict):
                try:
                    loaded = json.loads(output) if isinstance(output, str) else None
                except ValueError:
                    loaded = None
                if not isinstance(loaded, dict):
                    output = {**envelope, **({"error_message": output} if isinstance(output, str) and output else {})}
            return bool(result.ok), output


def _pre_script_params(agent, service, claim, kwargs):
    from ..agent_core.runtime.loop_models import RunParams
    from ..conversation.background_execution import _BackgroundRunControl
    from ..conversation.runtime import (
        _background_task_attributes,
        _background_thread_workspace_ref,
        _run_request,
    )
    from .execution_policy import scheduled_business_context

    thread = service.conversation_store.threads.require(claim.run["thread_id"])
    params = RunParams(request_id=f"{claim.run_id}-pre", run_id=claim.run_id, task_id=claim.run_id,
        source="scheduler_tool", root_user_prompt=claim.run["name"],
        conversation_task_binding_callback=_BackgroundRunControl(
            claim.run_id, None, workspace_ref=_background_thread_workspace_ref(agent, thread)),
        task_attributes=_background_task_attributes(thread.thread_id, _run_request(kwargs), agent, thread=thread),
        write_boundary={"task_id": claim.run_id})
    return replace(params, business_context=scheduled_business_context(agent, claim.run))


# 函数用途: 运行先跑脚本并得到观察；凭据只取监控创建或修改时绑定的系统，脚本运行时不能自己挑。
def observe_pre_script(agent, service, claim, kwargs) -> dict[str, object]:
    import threading

    from ..agent_core.runtime_mixin import current_prompt_scope
    from ..concurrency.interrupt import register_interrupt_callback
    from ..user_space.task_credential_verification import job_credential_targets
    from .execution import _claim_interrupt_names, _run_with_claim_interrupts

    run = claim.run
    arguments: dict[str, object] = {"action": "run", "script_id": str(run["pre_script"]),
                                    "inputs": deepcopy(run.get("pre_script_inputs") or {})}
    targets = [str(item) for item in job_credential_targets(agent.home_paths.owner_home_dir, run["job_id"]) or ()]
    if targets:
        arguments["credentials"] = targets
    params = _pre_script_params(agent, service, claim, kwargs)
    early = threading.Event()
    try:
        with register_interrupt_callback(early.set):
            future = service.monitor_pool.submit(
                agent.home_paths.owner_home_dir, run["job_id"], claim.run_id,
                partial(_run_with_claim_interrupts, _claim_interrupt_names(kwargs), early,
                        partial(_execute_pre_script_tool, agent, params, arguments)),
                run_params=params, bind_run_params=partial(current_prompt_scope, agent, params.root_user_prompt))
            ok, output = future.result()
    except InterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001 - 宿主侧失败也交给模型排查，不能当成"没新东西"
        from ..runtime_errors import compact_error_message

        return {"status": "failed", "exit_code": None, "stdout": "", "stderr_tail": "",
                "error_code": "SCHEDULER_PRE_SCRIPT_FAILED", "error_message": compact_error_message(exc)[:1024],
                "observed_at": time.time()}
    return observation_from_result(ok, output)


def _finish_quiet(agent, service, claim, signal, *, now: float) -> None:
    from ..conversation.task_run_closeout import settle_terminal_task_run

    service.conversation_store.tasks.update_status({
        "task_id": claim.run_id, "status": "completed", "expected_status": "active", "now": now})
    terminal = service.finish(claim, status="done", delivery_status="suppressed",
                              delivery_reason="pre_script_quiet", model_call_count=0, now=now)
    if terminal is not None:
        service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)
        settle_terminal_task_run(getattr(getattr(agent, "subagents", None), "runtime_db", None),
                                 service.conversation_store, task_id=claim.run_id)


# LLM: 先记 started 再跑脚本；重启续跑看到 started 只当结果未知交给模型，绝不自动重跑脚本。
# 函数用途: 决定本轮是否需要模型；返回 (是否继续模型轮, 注入结果后的参数)。
def admit_pre_script_work(agent, service, claim, signal, *, run_kwargs: dict, now: float) -> tuple[bool, dict]:
    if not str(claim.run.get("pre_script") or "").strip():
        return True, run_kwargs
    observation = claim.run.get("pre_script_observation")
    if observation is None:
        service.repository.record_pre_script(claim.run_id, claim.claim_id, {"status": "started", "observed_at": time.time()})
        observation = observe_pre_script(agent, service, claim, run_kwargs)
        observation = service.repository.record_pre_script(claim.run_id, claim.claim_id, observation)
    elif observation.get("status") == "started":
        observation = service.repository.record_pre_script(
            claim.run_id, claim.claim_id, {"status": "interrupted", "observed_at": time.time()})
    if observation.get("status") == "quiet":
        _finish_quiet(agent, service, claim, signal, now=now)
        return False, run_kwargs
    return True, inject_pre_script_context(run_kwargs, claim.run, observation)


__all__ = [
    "admit_pre_script_work",
    "inject_pre_script_context",
    "normalize_pre_script",
    "observation_from_result",
    "pre_script_block",
    "updated_pre_script",
    "_STATUSES",
]
