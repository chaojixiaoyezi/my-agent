"""双 owner 文件数棘轮的离线动作。python -m scripts.bench.storage_file_actions 输出候选数字。

用 264 的共享 Echo + 文件队列身份；直接驱动产品 worker，避免独立守护进程、
请求并发和周期性清理引入采样竞态。只创建新 Home，无重放既有目录入口。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

from scripts.bench.storage_file_census import fresh_sample
from scripts.bench.storage_file_classes import GATEWAY, LOCAL, USER

STEPS = ("first", "second", "new_thread", "scheduled", "subagent", "idle_600s")
PROFILE = "00000000-0000-4000-8000-000000000001"
SEED = "ou_synth_seed"
ROOT = Path(__file__).resolve().parents[2]


def _host(data):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.agent.settings.shared_model_catalog import initial_profile_key
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        home_paths_with_owner,
        resolve_owner_home,
    )

    config = AgentConfig(
        my_agent_home=str(data), gateway_per_user_owner_scoping=True, gateway_port=0,
        gateway_bind_host="127.0.0.1", model_backend="echo", enable_tools=False,
        enable_plugins=False, enable_subagents=True, enable_self_learning=False, mcp_servers={},
        memory_curator_enabled=False, memory_compact_remote_enabled=False, prompt_files=[],
        self_dev_worktree=str(data.parent / "unused"),
    )
    _check_config(config, data)
    owner = resolve_owner_home(data, OwnerIdentity.local_main())
    host = SimpleNamespace(home_paths=home_paths_with_owner(home_paths(data), owner), config=config)
    execute_model_profile_operation(host, "add", {"profile_id": PROFILE, "profile": {
        "transport": "offline", "model_backend": "echo", "capability": "agentic",
        "model_name": "fixture-echo"}})
    for operation in ("set_default", "set_initial"):
        execute_model_profile_operation(host, operation, {"profile_id": PROFILE})
    if initial_profile_key(host.home_paths) != "shared:" + PROFILE:
        raise ValueError("离线模型未生效")
    return SimpleAgent(config, owner.home_dir)


def _check_config(config, data):
    if (config.gateway_port != 0 or config.gateway_bind_host != "127.0.0.1"
            or config.my_agent_home != str(data) or not config.gateway_per_user_owner_scoping
            or config.api_base or config.api_key or config.feishu_app_id or config.feishu_app_secret
            or config.enable_tools or config.enable_self_learning or config.enable_plugins
            or config.mcp_servers or config.extension_plugins or config.agents_source_network_enabled
            or config.memory_curator_enabled or config.memory_compact_remote_enabled):
        raise ValueError("需要独立、无工具和无适配器的测试配置")


def _ask(base, kind, step, data):
    from agent_py_agent.agent.conversation.compact import conversation_scope
    from agent_py_agent.agent.conversation.host_actor import actor_from_scope
    from agent_py_agent.agent.gateway_parts import (
        GatewayAskParams,
        _process_gateway_requests,
        gateway_paths,
        read_json_file,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_agent
    from agent_py_agent.agent.settings.model_profiles import selected_model_config

    paths = gateway_paths(base)
    if paths.root != data / "owners/local/main/workspace/runtime/services/gateway":
        raise ValueError("网关根与夹具不一致")
    identity = ({"channel": "feishu", "channel_chat_type": "p2p", "channel_chat_id": "oc_" + SEED,
                 "channel_user_id": SEED, "canonical_user_id": SEED}
                if kind == USER else {"tui_streaming": True, "cli_chat_style": True})
    session = ("fixture-user" if kind == USER else "fixture-main") + (
        "-new" if step == "new_thread" else "-original")
    params = GatewayAskParams(prompt="Reply with ready.", save=True, chat_session_id=session, **identity)
    request_id, request, response = submit_gateway_ask(paths, params=params)
    # 请求和答复现在是 gateway_state.sqlite3 里的行，按网关自己的读口读
    payload = read_json_file(request)
    if payload["id"] != request_id:
        raise ValueError("本次合成请求不一致")
    agent = _resolve_request_agent(base, payload)
    expected = (data / "owners/providers/feishu/users" / SEED if kind == USER
                else data / "owners/local/main")
    if agent.home_paths.owner_home_dir != expected:
        raise ValueError("请求未归属预期合成 owner")
    _check_config(agent.config, data)
    model = selected_model_config(agent)
    if model.model_backend != "echo" or model.api_base or model.api_key or model.model_auth_ref:
        raise ValueError("只接受本地 Echo")
    if _process_gateway_requests(base, paths) != 1:
        raise RuntimeError("文件队列未精确处理一条")
    row = read_json_file(response)
    if (row.get("ok") is not True or row.get("status") not in {"done", "completed"}
            or "这是 echo 后端的本地响应。" not in str(row.get("response"))):
        raise RuntimeError("没有完成 Echo 回合")
    thread = agent.conversation_store.threads.resolve(
        channel=params.channel, channel_user_id=params.channel_user_id, channel_conversation_id=session)
    if not thread or not thread.thread_id:
        raise RuntimeError("没有找到已绑定线程")
    # 使用 Gateway 同一份已受理请求和已绑定的真实线程；不从名字猜测发起人。
    scope = conversation_scope(agent, thread, payload["conversation"])
    actor = actor_from_scope(agent, scope, thread.thread_id, request_id)
    if kind == USER:
        if (actor is None or actor.actor_id != SEED or actor.channel != "feishu"
                or actor.conversation_id != session or actor.entry_request_id != request_id
                or actor.source_thread_id != thread.thread_id or actor.owner_id != agent.home_paths.owner_id):
            raise ValueError("合成私聊与宿主签发的身份不一致")
    elif actor is not None:
        raise ValueError("本地入口不应带有 IM 身份")
    return agent, thread.thread_id, actor


def _one_tick(agent, thread, due):
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
        FakeDeliveryService,
    )
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest

    store = agent.conversation_store
    repo = agent.scheduler_repository
    repo.create_job(SchedulerJobCreateRequest(
        name="合成单次任务", prompt="Reply with ready.", thread_id=thread, now=due - 60,
        schedule={"kind": "at", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due)),
                  "timezone": "UTC"}, delivery={"mode": "none"}))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({
        "runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service,
    })
    scheduler.tick(now=due)
    _verify_job(agent)
    return scheduler


def _verify_job(agent):
    records, errors = agent.scheduler_repository.history()
    if (errors or len(records) != 1 or records[0]["status"] != "done"
            or agent.scheduler_repository.get_active_run(records[0]["run_id"])):
        raise RuntimeError("单次调度缺少唯一成功终态")


class SubagentNotCompleted(RuntimeError):
    """只传静态状态枚举，绝不带入输出、模型资料或错误正文。"""


def _subagent(agent, thread, actor):
    from agent_py_agent.agent.agent_core.orchestration.create_policy import create_task_attributes
    from agent_py_agent.agent.agent_core.runner.worker import (
        RunSubagentWorkerParams,
        _run_subagent_worker,
    )
    from agent_py_agent.agent.backends.base import EchoBackend
    from agent_py_agent.agent.conversation.host_actor import task_host_actor
    from agent_py_agent.agent.conversation.model_execution_scope import selected_model_scope
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings.model_profiles import inherited_model_config
    from agent_py_agent.agent.subagents.services.base import CreateRunParams

    # 直接 create_run 没有宿主的父档案快照；经选模作用域按实际父会话继承，不猜默认值。
    with selected_model_scope(agent, thread_id=thread):
        attrs = create_task_attributes({"attributes": {"conversation_thread_id": thread}}, agent)
        task = agent.subagents.create_run(params=CreateRunParams(
            goal="合成应答", thought="通过本机 Echo 返回结果", plan=["应答"], allowed_tools=[],
            attributes=attrs, host_channel_actor=actor))
    if task_host_actor(agent, task) != actor:
        raise ValueError("规范子任务未继承本轮宿主身份")
    model = inherited_model_config(agent, task)
    if model.model_backend != "echo" or model.api_base or model.api_key or model.model_auth_ref:
        raise ValueError("子任务没有继承离线 Echo")
    if task.parent_id or task.runner_active_attempt_id or task.status not in {"PLANNING", "PENDING"}:
        raise ValueError("要求全新、未派工的单子任务")
    failures = []
    workers = []

    class CountWorker(SimpleAgent):
        # 正式的 worker 类型参数：只校验原生选模和租约，不替换模型、请求或执行结果。
        def __init__(self, config, root, *, defer_mcp_connect=True):
            _check_config(config, agent.home_paths.root)
            if (config.model_backend != "echo" or config.model_auth_ref or not defer_mcp_connect
                    or not Path(root).is_relative_to(agent.home_paths.root)):
                raise ValueError("不接受外部路径或非 Echo 配置")
            super().__init__(config, root, defer_mcp_connect=defer_mcp_connect)
            workers.append(self)

        def run_subagent(self, *, params):
            _check_config(self.config, agent.home_paths.root)
            current = self.subagents.load(params.run_id)
            lease = current.attributes.get("runner_session", {})
            if (type(self.backend) is not EchoBackend or params.run_id != task.id
                    or self.home_paths.owner_home_dir != agent.home_paths.owner_home_dir
                    or task_host_actor(self, current) != actor
                    or not params.attempt_id or params.attempt_id != current.runner_active_attempt_id
                    or lease.get("attempt_id") != params.attempt_id or lease.get("status") != "running"):
                raise ValueError("未持有本户、本次尝试的活动租约或未选定 Echo")
            return super().run_subagent(params=params)

        def _handle_subagent_run_failure(self, params):
            # 底层将异常压成 FAILED；保留异常类型、调用行号，不打印消息和输入。
            failures.append(type(params.exc).__name__)
            failures.extend(str(line) for _, line in traceback.walk_tb(params.exc.__traceback__))
            return super()._handle_subagent_run_failure(params)

    # 与 CLI 的 --execute 一致，走 dispatch 鉴权、独立 worker 选模与会话租约；
    # 没有替换后端，不启动独立守护进程。外层进程统一限时。
    result = _run_subagent_worker(RunSubagentWorkerParams(
        config=agent.config, root=agent.root, run_id=task.id, instruction="Reply with ready.",
        dry_run=False, max_cards=0, probe=False, retry_reason="", local_store=agent.local_store,
        worker_agent_type=CountWorker))
    for worker in workers:
        worker.dispose_ephemeral_runtime_references()
    saved = agent.subagents.load(task.id)
    if not (result.ok and not result.dry_run and saved.status == "DONE"
            and result.turn_end_reason == "completed" and result.backend == "echo"
            and saved.attributes.get("runner_session", {}).get("status") == "completed"):
        statuses = ("DONE", "BLOCKED", "CANCELLED", "PENDING", "FAILED", "RUNNING")
        reasons = ("completed", "blocked", "aborted", "max_tokens", "interrupted", "error")
        raise SubagentNotCompleted(
            saved.status if saved.status in statuses else "UNKNOWN",
            result.turn_end_reason if result.turn_end_reason in reasons else "unknown",
            "echo" if result.backend == "echo" else "not_echo",
            "provider" if result.error_details.get("phase") == "provider_request" else "other",
            "worker" if saved.failure_type == "runner_worker_error" else "runner", *failures)


def _collect(data, snapshot):
    base = _host(data)
    owners, threads, actors, schedulers, samples = {}, {}, {}, {}, []
    due = int(time.time())
    try:
        for step in STEPS:
            for kind in (LOCAL, USER):
                if step in STEPS[:3]:
                    agent, thread, actor = _ask(base, kind, step, data)
                    if kind in owners and owners[kind] is not agent:
                        raise RuntimeError("合成 owner 已切换")
                    if step != "first" and (threads[kind] == thread) != (step == "second"):
                        raise RuntimeError("同线程或新线程条件未满足")
                    owners[kind], threads[kind], actors[kind] = agent, thread, actor
                elif step == "scheduled":
                    schedulers[kind] = _one_tick(owners[kind], threads[kind], due)
                elif step == "subagent":
                    _subagent(owners[kind], threads[kind], actors[kind])
                else:
                    # 产品的显式时钟入口。非守护进程实等，覆盖 +60 到 +600 秒各一分钟。
                    for offset in range(60, 601, 60):
                        if schedulers[kind].tick(now=due + offset):
                            raise RuntimeError("空闲期间出现新的后台工作")
                    _verify_job(owners[kind])
            row = snapshot()["classes"]
            if set(row) != {GATEWAY, LOCAL, USER}:
                raise RuntimeError("合成样本范围不符")
            samples.append(row)
    except Exception:
        # 失败轮只附已完成步骤的件数，不交付半份基线。
        print("PARTIAL", *[sum(v["files"] for v in row[kind].values())
                           for row in samples for kind in (LOCAL, USER, GATEWAY)])
        raise
    finally:
        base.scheduler_service.monitor_pool.shutdown()
    # 每列是该步后的实物数，不把任一步的绝对上限当作下一步的增量。
    counts = {}
    for kind in (LOCAL, USER, GATEWAY):
        labels = sorted({label for row in samples for label in row[kind]})
        counts[kind] = {
            label: [row[kind].get(label, {}).get("files", 0) for row in samples]
            for label in labels
        }
    return {"steps": list(STEPS), "counts": counts}


def measure():
    """进程独享模型配置、调度池和生命周期；只返回聚合序列，不读写基线。"""
    with tempfile.TemporaryDirectory(prefix="storage-worker-") as tmp:
        root = Path(tmp).resolve(strict=True)
        env = {"HOME": str(root), "MY_AGENT_HOME": str(root / "unused"), "TMPDIR": str(root),
               "PATH": os.defpath, "PYTHONPATH": str(ROOT), "LANG": "en_US.UTF-8"}
        flags = ["-X", "gil=0"] if sys._xoptions.get("gil") == "0" else []
        proc = subprocess.run([sys.executable, *flags, "-m", "scripts.bench.storage_file_actions"],
                              cwd=root, env=env, capture_output=True, timeout=48, check=False)
        lines = proc.stdout.splitlines()
        line = lines[-1] if lines else b""
        if proc.returncode or not line.startswith(b"COUNTS "):
            if line.startswith(b"FAIL "):
                partial = lines[-2] if len(lines) > 1 and lines[-2].startswith(b"PARTIAL ") else b""
                raise RuntimeError((line + b" " + partial).decode("ascii"))
            raise RuntimeError("合成动作没有产生完整回执")
        return json.loads(line[7:])


if __name__ == "__main__":
    # 命令行只打印本轮合成聚合，不提供写基线或选择既有 Home 的参数。
    try:
        with fresh_sample() as (home, take_snapshot):
            os.environ.update(HOME=str(home.parent), MY_AGENT_HOME=str(home), TMPDIR=str(home.parent))
            counts = _collect(home, take_snapshot)
        print("COUNTS", json.dumps(counts, sort_keys=True))
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        states = exc.args if isinstance(exc, SubagentNotCompleted) else ()
        print("FAIL", type(exc).__name__, *states, *[frame.lineno for frame in frames])
        sys.exit(1)
