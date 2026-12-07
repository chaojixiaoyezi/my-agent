"""定时续接子代理占槽僵尸回归：派生根还原、准入拒绝确定收口、Gateway 孤儿回收自愈与 /status 残留占槽展示。

全部走原 Agent/Store/RuntimeDB/运行索引/owner 容量投影、原 worker 与原 Gateway 回收入口；只有模型 backend 用计数替身，零网络。
local/main、飞书用户与飞书群 scoped owner 用同一断言。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.lifecycle import _bind_tasks_to_conversation
from agent_py_agent.agent.agent_core.runner import worker
from agent_py_agent.agent.agent_core.runner.dispatch import _runner_retry_reason
from agent_py_agent.agent.agent_core.runner.session_pool import (
    RunnerSessionPoolLease,
    runner_session_lease,
)
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation import runtime as conversation_runtime
from agent_py_agent.agent.conversation.control_commands import (
    ConversationTaskStatus,
    render_conversation_task_status,
)
from agent_py_agent.agent.conversation.im_task_status import (
    im_task_status_facts,
    snapshot_im_task_status,
)
from agent_py_agent.agent.conversation.task_promotion import _terminal_successor_task_id
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_context import (
    restore_current_subagent_context,
    set_current_subagent_context,
)
from agent_py_agent.agent.runtime_db.executor_liveness import mark_exited_attempt_unknown
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler.effect_scope import (
    SchedulerEffectRejected,
    scheduler_effect_scope,
)
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.models import RETRYABLE_RUNNER_FAILURE_TYPES, SubAgentTask
from agent_py_agent.agent.subagents.services.lifecycle_runner_attempts import (
    settle_orphaned_running_page,
)
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.subagents.services.runtime_closeout import pending_closeout
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import (
    _age_index,
    _observed_for,
    _residual,
    _sweep,
)
from agent_py_agent.tests.test_scheduler_event_effects import _effects, _pause
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery

# 生产事故形态：续接子代理停在 RUNNING 两周无人续写。
_STALE_SECONDS = 14 * 86400
# 默认 owner 策略的子代理总名额，事故里 50/50 占满。
_OWNER_CAP = 50
_SETTLED = "SUBAGENT_RUNNER_ORPHAN_SETTLED"
_OWNERS = {
    "local_main": ({}, ("owners", "local", "main")),
    "feishu_user": ({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                     "my_agent_owner_id": "ou_5a1c7f0e9d2b4c6a8e3f1d0b7c9a2e4f"},
                    ("owners", "providers", "feishu", "users", "ou_5a1c7f0e9d2b4c6a8e3f1d0b7c9a2e4f")),
    "feishu_group": ({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "group",
                      "my_agent_owner_id": "oc_3b9e1d7a5c2f4e6b8a0d1c3e5f7a9b2d"},
                     ("owners", "providers", "feishu", "groups", "oc_3b9e1d7a5c2f4e6b8a0d1c3e5f7a9b2d")),
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket

    def forbidden(*_args, **_kwargs):
        pytest.fail("僵尸回收探针禁止网络")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


@pytest.fixture(autouse=True)
def _clean_capacity_supervision():
    oc._SUPERVISION_CHECKED.clear()
    yield
    oc._SUPERVISION_CHECKED.clear()
    oc._SUPERVISION_SINCE.clear()


# LLM: Q-26：进程级 SQLite 缓存额度（96）在同一进程的测试之间共用；本文件每个 owner 都开多库，前面的用例（及 CI 同批的
#   其它文件）留下的闲置连接会占满缓存名额，之后每次取连接都重开不缓存，单个用例从约 15 秒拖到 30–45 秒。
#   每个用例开始前按闲置期限到期回收一遍。
# 函数用途: 用例开始前回收同进程别的测试留下的闲置与停放连接。
@pytest.fixture(autouse=True)
def _retire_leftover_idle_connections():
    sqlite_pool.retire_idle_connections(now=sqlite_pool._now() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS)


class _CountingBackend(EchoBackend):
    def __init__(self, *, interrupt: bool = False):
        super().__init__()
        self.calls = 0
        self.interrupt = interrupt

    def generate(self, prompt, on_chunk=None, **kwargs):
        self.calls += 1
        if self.interrupt:
            raise InterruptedError("synthetic runner interrupt")
        return super().generate(prompt, on_chunk=on_chunk, **kwargs)


def _agent(tmp_path: Path, owner: str) -> SimpleAgent:
    root = tmp_path / "workspace"
    root.mkdir(exist_ok=True)
    options, relative = _OWNERS[owner]
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                                    enable_tools=False, memory_path="memory.jsonl", **options), root)
    assert Path(agent.home_paths.owner_home_dir).relative_to(tmp_path / "home").parts == relative
    return agent


# 函数用途: 用原 task_promotion 派生规则生成续接身份：首个 -continue-<hex>，同请求回访得到 -visit-2。
def _derived_roots(base_id: str) -> tuple[str, str]:
    rows = [SimpleNamespace(task_id=base_id, task_path="/owner/tasks/current", status="active")]
    store = SimpleNamespace(tasks=SimpleNamespace(
        link_report=lambda _thread, task_id: (next((row for row in rows if row.task_id == task_id), None), None),
        context_report=lambda _thread, **_kwargs: ([], [], [], {"history_positions": len(rows)})))
    first = _terminal_successor_task_id(store, "thread", base_id=base_id, source_id="om_event",
                                        task_path="/owner/tasks/earlier")
    rows.append(SimpleNamespace(task_id=first, task_path="/owner/tasks/earlier", status="superseded"))
    second = _terminal_successor_task_id(store, "thread", base_id=base_id, source_id="om_event",
                                         task_path="/owner/tasks/earlier")
    assert first.startswith(f"{base_id}-continue-") and second == f"{first}-visit-2"
    return first, second


# LLM: 事件订阅按原校验绑定：群 owner 订阅本群；本人 owner（飞书用户、local/main）用本人 OAuth 规则、创建者即订阅者。
# 函数用途: 取该 owner 的飞书来源会话及其准确群/发起人（同一请求幂等返回同一会话）。
def _feishu_origin(agent: SimpleAgent, owner: str):
    owner_id = _OWNERS[owner][0].get("my_agent_owner_id", "")
    chat_id = owner_id if owner == "feishu_group" else "oc_a"
    actor = owner_id if owner == "feishu_user" else "ou_a"
    thread = agent.conversation_store.threads.get_or_create({"canonical_user_id": actor, "channel": "feishu",
        "channel_user_id": actor, "channel_conversation_id": chat_id, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir), "cwd": str(agent.root), "now": 900})
    return thread, chat_id, actor


# 函数用途: 在指定 owner 下建一个事件来源定时任务并让它的运行进入 running（与 test_scheduler_event_effects._case 同源）。
def _scheduled_run(agent: SimpleAgent, owner: str) -> SimpleNamespace:
    repo = agent.scheduler_repository
    thread, chat_id, actor = _feishu_origin(agent, owner)
    source = {"channel": "feishu", "event_type": "message", "app_id": "cli_receiver", "tenant_key": "tenant_a",
              "chat_id": chat_id, "sender_type": "bot", "sender_id_type": "app_id", "sender_ids": ["cli_source"],
              "proofs": [{"sender_id": "cli_source", "source_message_id": "om_source"}]}
    if owner != "feishu_group":
        source.update(subscriber_actor_id=actor, authorization_source="personal_rule_oauth")
    job = repo.create_job(SchedulerJobCreateRequest(name="synthetic", prompt="synthetic", thread_id=thread.thread_id,
        schedule={"kind": "event_source", "source": source}, creator={"channel": "feishu", "actor_id": actor},
        delivery={"mode": "origin", "reply_policy": "explicit"}, now=900))[0]
    event = {key: source[key] for key in ("channel", "event_type", "app_id", "tenant_key", "chat_id", "sender_type",
                                          "sender_id_type")}
    event.update(sender_id="cli_source", message_id="om_event", ingress_id="ingress_event", content="synthetic",
                 created_at=901)
    assert repo.accept_source_event(event, now=1000)["status"] == "accepted"
    agent.scheduler_service.enqueue_ready_runs(now=1000)
    run = repo.active_runs_by_job()[0][job["job_id"]]
    claim = repo.claim_run(run["run_id"], lease_seconds=30, now=1001)
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=1001)
    assert run["run_id"].startswith("srun_")
    return SimpleNamespace(agent=agent, repo=repo, job=job, run=repo.get_active_run(run["run_id"]))


def _child(agent: SimpleAgent, root: str, goal: str = "定时续接巡检", *, thread_id: str = "") -> SubAgentTask:
    attributes = {"conversation_task_id": root, **({"conversation_thread_id": thread_id} if thread_id else {})}
    return agent.subagents.create_run(goal=goal, thought="", plan=["执行"], parent_id=root, root_id=root,
                                      attributes=attributes)


# LLM: 主根 TaskLink 冻结原飞书发起人（定时续接由 task_promotion 继任时沿用原根宿主身份），子代理据此恢复身份。
# 函数用途: 在原飞书来源会话里登记一个主根（派生续接根或普通请求根），返回该会话 ID。
def _bind_feishu_root(agent: SimpleAgent, owner: str, task_id: str) -> str:
    from agent_py_agent.agent.conversation.host_actor import HostChannelActor

    thread, chat_id, actor_id = _feishu_origin(agent, owner)
    actor = HostChannelActor(owner_id=agent.home_paths.owner_id, source_thread_id=thread.thread_id,
                             entry_request_id=f"entry:{task_id}", channel="feishu", conversation_id=chat_id,
                             actor_id=actor_id)
    agent.conversation_store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "定时续接",
                                         "status": "active"}, host_channel_actor=actor)
    return thread.thread_id


def _index_active(manager, run_id: str):
    with manager.persistence.run_index.committed() as db:
        row = db.execute("SELECT active FROM runs WHERE run_id=?", (run_id,)).fetchone()
    return None if row is None else row[0]


def _locator(manager, run_id: str) -> dict:
    return json.loads((Path(manager.workspace) / run_id / "task.json").read_text(encoding="utf-8"))


def _age(manager, run_id: str, seconds: float = _STALE_SECONDS) -> None:
    moment = time.time() - seconds

    def stale(current):
        current.updated_at = moment
        current.heartbeat_at = moment
        attrs = dict(current.attributes or {})
        session = attrs.get("runner_session")
        if isinstance(session, dict):
            attrs["runner_session"] = {**session, "heartbeat_at": moment,
                                       **({"ended_at": moment} if session.get("ended_at") else {})}
        current.attributes = attrs
    manager.mutate(run_id, stale)


# LLM: 生产落盘形态逐步用原 API 复现：执行轮已激活并发布会话 → 模型调用前被中断按 InterruptedError 收口，
#   运行账先记 cancelled、会话正常退出 → 旧 worker 跳过 FAILED 结果门，规范记录停在 RUNNING →
#   执行轮引用被放弃清空 → 两周无人续写。给 thread_id 时按 create_subagents 原绑定把子代理挂进父会话活动链接；
#   runtime_status 换成 done/failed 得到运行账其它终态的同形残留。
# 函数用途: 造一个与事故现场同形的占槽僵尸，返回 run_id。
def _production_zombie(agent: SimpleAgent, root: str, index: int, *, age: bool = True, thread_id: str = "",
                       runtime_status: str = "cancelled") -> str:
    manager = agent.subagents
    child = _child(agent, root, f"定时续接巡检 #{index}", thread_id=thread_id)
    if thread_id:
        assert _bind_tasks_to_conversation(agent, [child]) == []
    attempt = manager.lifecycle.prepare_runner_attempt(child.id).runner_active_attempt_id
    agent_run_id = manager.runtime_db.agent_run_for_run_id(child.id)["agent_run_id"]
    with runner_session_lease(RunnerSessionPoolLease(manager=manager, run_id=child.id,
                                                     worker_id=f"subagent-worker:{child.id}", attempt_id=attempt)):
        manager.runtime_db.settle_agent_run(agent_run_id=agent_run_id, status=runtime_status, attempt_id=attempt)
    manager.lifecycle.abandon_runner_attempt(child.id, attempt, reason="runner_exited_without_result")
    if age:
        _age(manager, child.id)
    return child.id


def _assert_production_shape(manager, run_id: str, root: str) -> None:
    locator = _locator(manager, run_id)
    assert (locator["status_mirror"], locator["task_id"], locator["root_id"]) == ("RUNNING", root, root)
    task = manager.load(run_id)
    assert task.status == "RUNNING" and task.runner_active_attempt_id == "" and task.error_code == ""
    session = task.attributes["runner_session"]
    assert session["status"] == "completed" and time.time() - float(session["heartbeat_at"]) > _STALE_SECONDS - 60
    assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == "cancelled"
    assert _index_active(manager, run_id) == 1


def _gateway(agent: SimpleAgent) -> BackgroundMainAgentScheduler:
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=_RetryDelivery())
    return BackgroundMainAgentScheduler({"runtime": runtime, "store": agent.conversation_store})


# 函数用途: 按 Gateway 规划拍的方式推进带 deadline 的孤儿回收，直到本轮走完；返回实际执行的片数。
def _gateway_reclaim(scheduler, *, budget: float = 2.0, max_ticks: int = 400) -> int:
    slot = conversation_runtime._ORPHAN_RECLAIM_SLOT
    submitted = []
    for _ in range(max_ticks):
        scheduler._reclaim_orphaned_attempts(now=time.time(), deadline=time.monotonic() + budget)
        future = getattr(scheduler, "_orphan_reclaim_future", None)
        if future is not None:
            if not any(future is seen for seen in submitted):
                submitted.append(future)
            future.result(timeout=120)
            # 片结果回调释放进程级工位后再走下一拍，与 Gateway 下一拍竞争工位的时序一致。
            assert slot.acquire(timeout=30)
            slot.release()
            continue
        if getattr(scheduler, "_orphan_reclaim_sweep", None) is None and getattr(
                scheduler, "_orphan_reclaim_last_at", 0.0):
            return len(submitted)
    pytest.fail("Gateway 孤儿回收没有在有界拍数内走完")


def _owner_reservation(agent):
    from agent_py_agent.agent.agent_core.orchestration.capacity import (
        owner_capacity_caps,
        reserve_owner_creation_capacity,
    )

    caps = owner_capacity_caps(agent)
    assert caps["owner_cap"] == _OWNER_CAP
    return reserve_owner_creation_capacity(agent, caps, 1, [f"subagent-probe-{uuid.uuid4().hex[:8]}"])


# ---------------------------------------------------------------- Part 1：派生续接身份还原成原定时根


@pytest.mark.parametrize("visit", [0, 1], ids=["continue", "continue_visit_2"])
def test_derived_continuation_ids_pass_scope_through_original_scheduled_run(tmp_path, visit):
    case = _scheduled_run(_agent(tmp_path, "feishu_group"), "feishu_group")
    derived = _derived_roots(case.run["run_id"])[visit]

    with scheduler_effect_scope(case.agent, derived, "direct-call", kind="model"):
        assert list(_effects(case)) == ["model:direct-call"], "直接 task_id 路径按原定时运行取得开始资格"
    assert _effects(case) == {}

    child = SubAgentTask(id=f"child-{visit}", goal="合成任务", thought="", plan=[], root_id=derived, parent_id=derived)
    case.agent.subagents.save(child)
    previous = set_current_subagent_context(case.agent, run_id=child.id)
    try:
        # 模型自报的前台 task 不能覆盖真实 runner 的 root_id。
        with scheduler_effect_scope(case.agent, "fake-foreground", "child-call", kind="model"):
            assert list(_effects(case)) == ["model:child-call"], "子代理 root_id 路径同一还原规则"
    finally:
        restore_current_subagent_context(case.agent, previous)
    assert _effects(case) == {}

    _pause(case)
    with pytest.raises(SchedulerEffectRejected) as rejected:
        with scheduler_effect_scope(case.agent, derived, "after-pause", kind="model"):
            pytest.fail("原定时根已暂停，派生身份不得开始副作用")
    assert rejected.value.error_code == "SCHEDULER_EVENT_EFFECT_RETIRED"
    assert _effects(case) == {}


def test_only_exact_derivation_grammar_is_normalized(tmp_path):
    case = _scheduled_run(_agent(tmp_path, "feishu_group"), "feishu_group")
    base = case.run["run_id"]
    for suffix in ("-continue-ABCDEF12", "-continue-abcdef1", "-continue-abcdef123", "-continue-abcdef12-visit-1",
                   "-continue-abcdef12-visit-0", "-continue-abcdef12-visit-02", "-continue-abcdef12-visit-",
                   "-continue-abcdef12-continue-0badc0de", "-retry-abcdef12", "-continue-abcdef12-extra", "-x"):
        with pytest.raises(SchedulerEffectRejected) as rejected:
            with scheduler_effect_scope(case.agent, base + suffix, "call", kind="model"):
                pytest.fail(f"非派生语法 {suffix} 不能借原根获准")
        assert rejected.value.error_code == "SCHEDULER_EFFECT_SOURCE_UNAVAILABLE", suffix
    missing = f"srun_{uuid.uuid4().hex}-continue-0badc0de"
    with pytest.raises(SchedulerEffectRejected, match="SCHEDULER_EFFECT_SOURCE_UNAVAILABLE"):
        with scheduler_effect_scope(case.agent, missing, "call", kind="model"):
            pytest.fail("还原后的原根不存在时仍按来源不可核验拒绝")
    # 非 srun_ 身份即使带同形后缀也仍是普通前台任务，不读 scheduler。
    with scheduler_effect_scope(case.agent, "task-ordinary-continue-abcdef12", "call", kind="model"):
        pass
    assert _effects(case) == {}


# ---------------------------------------------------------------- Part 2：准入拒绝走原 worker 确定 FAILED 收口


@pytest.mark.parametrize("owner", ["local_main", "feishu_user", "feishu_group"])
@pytest.mark.parametrize("code", ["SCHEDULER_EVENT_EFFECT_RETIRED", "SCHEDULER_EFFECT_SOURCE_UNAVAILABLE"])
def test_scheduler_rejection_settles_failed_and_releases_slot_without_retry(tmp_path, monkeypatch, owner, code):
    agent = _agent(tmp_path, owner)
    if code == "SCHEDULER_EVENT_EFFECT_RETIRED":
        case = _scheduled_run(agent, owner)
        root = _derived_roots(case.run["run_id"])[1]
        _pause(case)
    else:
        root = f"srun_{uuid.uuid4().hex}-continue-0badc0de"
    reads = []
    original = type(agent.scheduler_repository).effect_run

    def counted(repo, run_id):
        reads.append(run_id)
        return original(repo, run_id)
    monkeypatch.setattr(type(agent.scheduler_repository), "effect_run", counted)
    manager = agent.subagents
    child = _child(agent, root, thread_id=_bind_feishu_root(agent, owner, root))
    assert _index_active(manager, child.id) == 1 and oc.owner_active_count(manager) == 1
    backend = _CountingBackend()

    result = worker._run_subagent_worker(worker.RunSubagentWorkerParams(
        config=agent.config, root=agent.root, run_id=child.id, instruction="", dry_run=False, max_cards=1,
        probe=False, retry_reason="", timeout_seconds=0, backend_override=backend))

    assert result.status == "FAILED" and code in result.message
    task = manager.load(child.id)
    assert (task.status, task.error_code) == ("FAILED", code)
    assert task.failure_type not in RETRYABLE_RUNNER_FAILURE_TYPES and _runner_retry_reason(task, 3) == ""
    assert task.error_details["effect_outcome"] == "not_started"
    assert task.error_details["phase"] == "scheduler_effect_admission" and task.error_details["next_action"]
    assert backend.calls == 0, "准入拒绝发生在模型请求之前"
    canonical = root.split("-continue-")[0]
    assert reads == [canonical], "派生根还原后只读一次原根，瞬断重试零次"
    assert task.runner_active_attempt_id == "" and pending_closeout(task) is None
    assert _index_active(manager, child.id) == 0 and oc.owner_active_count(manager) == 0
    assert manager.runtime_db.agent_run_for_run_id(child.id)["status"] == "failed"


def test_scheduler_rejection_is_never_provider_transient():
    from agent_py_agent.agent.agent_core import provider_transient_auto_resume as transient

    for code in ("SCHEDULER_EVENT_EFFECT_RETIRED", "SCHEDULER_EFFECT_SOURCE_UNAVAILABLE"):
        exc = SchedulerEffectRejected(code)
        assert not isinstance(exc, InterruptedError) and exc.error_code == code
        with pytest.raises(SchedulerEffectRejected):
            transient._raise_unless_provider_transient(exc)
        assert transient._bounded_extra_retry_reason(exc, {}, has_delays=True) == ""


# ---------------------------------------------------------------- Part 3：Gateway 孤儿回收自愈


@pytest.mark.parametrize("owner", ["local_main", "feishu_user", "feishu_group"])
def test_gateway_reclaim_heals_production_shaped_zombies_from_full_to_empty(tmp_path, owner):
    agent = _agent(tmp_path, owner)
    manager = agent.subagents
    assert agent.owner_policy.max_subagents == _OWNER_CAP
    first, visit = _derived_roots(f"srun_{uuid.uuid4().hex}")
    zombies = [_production_zombie(agent, first if index % 2 else visit, index) for index in range(_OWNER_CAP)]
    for run_id in zombies:
        root = manager.load(run_id).root_id
        assert root in (first, visit)
        _assert_production_shape(manager, run_id, root)
        task_dir = manager.load(run_id).task_dir
        assert task_dir
        (Path(task_dir) / "partial-findings.md").write_text(f"{run_id} 已有产出\n", encoding="utf-8")
    assert oc.owner_active_count(manager) == _OWNER_CAP
    refused = _owner_reservation(agent)
    assert refused.error_code == "SUBAGENT_CAPACITY_EXCEEDED" and refused.effect_outcome == "not_started"

    slices = _gateway_reclaim(_gateway(agent))

    assert slices >= 1
    for run_id in zombies:
        task = manager.load(run_id)
        assert (task.status, task.error_code, task.failure_type) == ("FAILED", _SETTLED, "status_failed")
        assert task.error_details["phase"] == "gateway_orphan_reclaim"
        assert task.error_details["cause"]["proof"] == "runtime_terminal"
        assert _runner_retry_reason(task, 3) == "" and _index_active(manager, run_id) == 0
        assert (Path(task.task_dir) / "partial-findings.md").read_text(encoding="utf-8") == f"{run_id} 已有产出\n"
        assert _locator(manager, run_id)["status_mirror"] == "FAILED"
    assert oc.owner_active_count(manager) == 0
    admitted = _owner_reservation(agent)
    assert isinstance(admitted, oc.OwnerCapacityReservation), "名额从 50/50 恢复到 0/50，新的创建可获准"
    assert oc.release_owner_reservation(admitted, manager=manager)


@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_gateway_reclaim_leaves_live_fresh_and_recovery_blocked_runs_alone(tmp_path, owner):
    from agent_py_agent.agent.subagents.runner_session_liveness import runner_session_of

    agent = _agent(tmp_path, owner)
    manager, repo = agent.subagents, agent.subagents.runtime_db
    root = _derived_roots(f"srun_{uuid.uuid4().hex}")[0]
    # 5 个仍在册的 RUNNING 保护项 + 45 个僵尸正好 50/50；受阻运行本就不占名额。
    zombies = [_production_zombie(agent, root, index) for index in range(_OWNER_CAP - 5)]
    protected = {}
    with ExitStack() as stack:
        # 存活 runner：会话心跳由原租约后台续写。
        live = _child(agent, root, "仍在执行")
        attempt = manager.lifecycle.prepare_runner_attempt(live.id).runner_active_attempt_id
        stack.enter_context(runner_session_lease(RunnerSessionPoolLease(
            manager=manager, run_id=live.id, worker_id=f"subagent-worker:{live.id}", attempt_id=attempt)))
        protected["live"] = live.id
        # 同形残留但刚结束不久：静默未超过部署阈值。
        protected["fresh_quiet"] = _production_zombie(agent, root, 900, age=False)
        # 崩溃形态（会话仍记 running、进程已不在）：归死执行者监督续派或补投影，这里不抢。
        crashed = _child(agent, root, "崩溃遗留")
        crash_attempt = manager.lifecycle.prepare_runner_attempt(crashed.id).runner_active_attempt_id
        assert manager.save_runner_session(crashed.id, {"status": "running", "heartbeat_at": time.time(),
            "session_id": f"session-{crashed.id}", "attempt_id": crash_attempt, "process_epoch": "1-dead"},
            now=time.time())
        _age(manager, crashed.id)
        protected["crashed_session"] = crashed.id
        # recovery_block：执行者退出但运行账未知，只能人工恢复。
        blocked = _child(agent, root, "运行账未知")
        blocked_attempt = manager.lifecycle.prepare_runner_attempt(blocked.id).runner_active_attempt_id
        mark_exited_attempt_unknown(repo, {"attempt_id": blocked_attempt,
                                           "agent_run_id": repo.agent_run_for_run_id(blocked.id)["agent_run_id"]})
        assert repo.agent_run_recovery_block_for_run_id(blocked.id) is not None
        manager.lifecycle.abandon_runner_attempt(blocked.id, blocked_attempt, reason="runner_exited_unknown")
        _age(manager, blocked.id)
        protected["recovery_block"] = blocked.id
        # 运行账仍有在册执行轮（running）：先归原孤儿 attempt 回收，本段不越权。
        registered = _child(agent, root, "运行账在册")
        registered_attempt = manager.lifecycle.prepare_runner_attempt(registered.id).runner_active_attempt_id
        manager.lifecycle.abandon_runner_attempt(registered.id, registered_attempt, reason="runner_pointer_lost")
        _age(manager, registered.id)
        protected["runtime_attempt_running"] = registered.id
        # 已受阻的运行不在 RUNNING 成员里。
        waiting = _child(agent, root, "等待输入")
        manager.lifecycle.prepare_runner_attempt(waiting.id)
        manager.lifecycle.set_status(waiting.id, "BLOCKED")
        _age(manager, waiting.id)
        protected["blocked"] = waiting.id
        before = {name: (manager.load(run_id), _index_active(manager, run_id)) for name, run_id in protected.items()}
        assert oc.owner_active_count(manager) == _OWNER_CAP

        _gateway_reclaim(_gateway(agent))

        for run_id in zombies:
            assert manager.load(run_id).error_code == _SETTLED
        for name, run_id in protected.items():
            task, index_active = manager.load(run_id), _index_active(manager, run_id)
            assert task.status == before[name][0].status and task.error_code == "", name
            assert task.runner_active_attempt_id == before[name][0].runner_active_attempt_id, name
            assert index_active == before[name][1] == (0 if name == "blocked" else 1), name
        assert runner_session_of(manager.load(protected["live"]))["status"] == "running"
        assert repo.agent_run_recovery_block_for_run_id(protected["recovery_block"]) is not None
        assert oc.owner_active_count(manager) == len(protected) - 1


@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_real_worker_interrupt_zombie_heals_through_gateway(tmp_path, owner):
    agent = _agent(tmp_path, owner)
    manager = agent.subagents
    root = f"gwreq-msg-{uuid.uuid4().hex}"
    child = _child(agent, root, thread_id=_bind_feishu_root(agent, owner, root))
    backend = _CountingBackend(interrupt=True)
    result = worker._run_subagent_worker(worker.RunSubagentWorkerParams(
        config=agent.config, root=agent.root, run_id=child.id, instruction="", dry_run=False, max_cards=1,
        probe=False, retry_reason="", timeout_seconds=0, backend_override=backend))
    # 原 worker 链（修复后仍可达）：模型调用被中断，运行账按中断记 cancelled，FAILED 结果被终态冲突拒绝，规范记录仍占名额。
    assert backend.calls == 1
    assert result.status == "RUNNING" and manager.load(child.id).status == "RUNNING"
    assert manager.runtime_db.agent_run_for_run_id(child.id)["status"] == "cancelled"
    assert oc.owner_active_count(manager) == 1
    _age(manager, child.id)

    _gateway_reclaim(_gateway(agent))

    task = manager.load(child.id)
    assert (task.status, task.error_code) == ("FAILED", _SETTLED)
    assert task.error_details["cause"]["runtime_attempt_status"] == "cancelled"
    assert _index_active(manager, child.id) == 0 and oc.owner_active_count(manager) == 0


@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_reclaim_page_is_bounded_resumable_and_obeys_deadline(tmp_path, owner):
    agent = _agent(tmp_path, owner)
    manager = agent.subagents
    owner_home = agent.home_paths.owner_home_dir
    zombies = {_production_zombie(agent, _derived_roots(f"srun_{uuid.uuid4().hex}")[0], index)
               for index in range(_OWNER_CAP)}

    assert settle_orphaned_running_page(manager, owner_home=owner_home, after="", deadline=time.monotonic(),
                                        limit=7) == "", "到期即带原游标返回，一条也不处理"
    assert oc.owner_active_count(manager) == _OWNER_CAP

    holder_ready, release = threading.Event(), threading.Event()

    def hold_creation_guard():
        with manager.creation_guard():
            holder_ready.set()
            release.wait(30)
    holder = threading.Thread(target=hold_creation_guard)
    holder.start()
    try:
        assert holder_ready.wait(30)
        assert settle_orphaned_running_page(manager, owner_home=owner_home, after="",
                                            deadline=time.monotonic() + 30, limit=7) == "", "创建锁忙时不等待"
    finally:
        release.set()
        holder.join(30)
    assert oc.owner_active_count(manager) == _OWNER_CAP

    cursor, pages, settled = "", 0, []
    while cursor is not None:
        before = oc.owner_active_count(manager)
        cursor = settle_orphaned_running_page(manager, owner_home=owner_home, after=cursor,
                                              deadline=time.monotonic() + 30, limit=7)
        pages += 1
        settled.append(before - oc.owner_active_count(manager))
        assert pages <= 20
    assert max(settled) <= 7 and sum(settled) == _OWNER_CAP and pages == 8
    assert all(manager.load(run_id).error_code == _SETTLED for run_id in zombies)

    outside = tmp_path / "other-owner-home"
    outside.mkdir()
    assert settle_orphaned_running_page(manager, owner_home=outside, after="", deadline=time.monotonic() + 30,
                                        limit=7) is None, "工作区不在本 Gateway owner home 下时不处理"


def test_unmanaged_projects_keep_rf_w8_mark_only_contract(tmp_path):
    from agent_py_agent.tests.test_rf_w8_owner_capacity_unsupervised import _manager

    manager = _manager(tmp_path, "pytest-left-behind")
    stuck = manager.create_run(goal="宿主已退出的运行", root_id="root", parent_id="root")
    _age(manager, stuck.id)
    assert settle_orphaned_running_page(manager, owner_home=tmp_path / "owner-home", after="",
                                        deadline=time.monotonic() + 30, limit=100) is None
    assert manager.load(stuck.id).status != "FAILED" and _index_active(manager, stuck.id) == 1


# ---------------------------------------------------------------- Part 3 跟进：冷 owner 发现、保留拍、父级交付与 done 投影

# 超过 /status 单次核读的活动链接上限（control_service._STATUS_VIEW_MAX_TASK_LINKS=32）的同会话子代理数。
_BOUND_CHILDREN = 40
# 保留拍测试里的空闲期限（秒）：远小于造残留的耗时，候选一定已空闲。
_IDLE_SECONDS = 0.05


# 函数用途: 建一个开了按用户分 owner 的 Gateway 基础 agent（local/main），scoped owner 由原 owner 池构造。
def _gateway_base(tmp_path: Path, **options) -> SimpleAgent:
    root = tmp_path / "workspace"
    root.mkdir(exist_ok=True)
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_tools=False,
                                   memory_path="memory.jsonl", gateway_per_user_owner_scoping=True, **options), root)


def _owner_key(identity: OwnerIdentity) -> tuple[str, str, str]:
    return identity.provider, identity.owner_kind, identity.owner_id


def _scoped_identity(owner: str) -> OwnerIdentity:
    options = _OWNERS[owner][0]
    if options["my_agent_owner_kind"] == "group":
        return OwnerIdentity.provider_group("feishu", options["my_agent_owner_id"])
    return OwnerIdentity.provider_user("feishu", options["my_agent_owner_id"])


# 函数用途: 只读统计该 owner 运行账里某类事件条数。
def _runtime_event_count(agent: SimpleAgent, event_type: str) -> int:
    path = runtime_db_path(Path(agent.home_paths.owner_home_dir))
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
        return connection.execute("SELECT count(*) FROM runtime_events WHERE event_type=?", (event_type,)).fetchone()[0]


# LLM: 事故现场：Gateway 重启后冷飞书 owner 名下只有运行账已 cancelled 的 RUNNING 残留——唤醒规则有意不把它当活，owner 不进硬登记、
#   没有常驻调度器，也没有用户来消息。Gateway 孤儿回收控制器（常驻循环与同步入口）自己发现并分片结清，原唤醒合同不变。
#   常驻循环里结清片与种入发现并发，收口在途时 owner 会被短暂判成硬事实登记进硬登记表；tick_turns_hard 把这一步确定化：
#   转硬后控制器照样把本轮结清走完，不停在等常驻调度器接手的空档里。
@pytest.mark.parametrize(("owner", "entry"), [("feishu_user", "loop"), ("feishu_group", "tick"),
                                              ("feishu_user", "tick_turns_hard")])
def test_cold_feishu_owner_is_discovered_and_healed_by_gateway_reconciler_without_traffic(
        tmp_path, monkeypatch, owner, entry):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool
    from agent_py_agent.agent.owner_scoped_pool import shared_active_owner_registry
    from agent_py_agent.cli import gateway_loops

    identity = _scoped_identity(owner)
    scoped = _owner_pool(_gateway_base(tmp_path)).get(identity)
    manager, home = scoped.subagents, Path(scoped.home_paths.owner_home_dir)
    assert home.relative_to(tmp_path / "home").parts == _OWNERS[owner][1]
    first, visit = _derived_roots(f"srun_{uuid.uuid4().hex}")
    zombies = [_production_zombie(scoped, first if index % 2 else visit, index) for index in range(_OWNER_CAP)]
    for run_id in zombies:
        _assert_production_shape(manager, run_id, manager.load(run_id).root_id)
    assert oc.owner_active_count(manager) == _OWNER_CAP
    assert _owner_reservation(scoped).error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    # 原唤醒合同：运行账已收口的 RUNNING 投影不是唤醒事实，冷 owner 不会因此被种进硬登记。
    assert discovery._has_unfinished_subagent_run(home) is False and discovery._owner_has_hard_facts(home) is False

    restarted = _gateway_base(tmp_path, orphan_supervision_interval_seconds=1)
    monkeypatch.setattr(gateway_loops, "_gateway_agent_from_context", lambda _context: restarted)
    reconciler = gateway_loops._GatewayOrphanReconciler(SimpleNamespace(agent=restarted, config_path=tmp_path / "x"))
    registry = shared_active_owner_registry(restarted)
    if entry == "loop":
        stop = threading.Event()
        loop = threading.Thread(target=reconciler.run, args=(stop,), name="orphan-reconcile-probe", daemon=True)
        loop.start()
        try:
            deadline = time.monotonic() + 180
            while (oc.owner_active_count(manager) or reconciler._orphan_owners) and time.monotonic() < deadline:
                time.sleep(0.2)
        finally:
            stop.set()
            loop.join(30)
            for future in list(reconciler._owner_inflight.values()):
                future.result(timeout=60)
        assert not loop.is_alive()
    else:
        for index in range(200):
            reconciler.tick()
            if index == 0 and entry == "tick_turns_hard":
                assert list(reconciler._orphan_owners) == [_owner_key(identity)]
                assert 0 < oc.owner_active_count(manager) < _OWNER_CAP, "第一片只结清了一部分"
                registry.record(identity)
            if not oc.owner_active_count(manager) and not reconciler._orphan_owners:
                break

    assert oc.owner_active_count(manager) == 0, "冷 owner 的占槽残留全部结清"
    for run_id in zombies:
        task = manager.load(run_id)
        assert (task.status, task.error_code, task.failure_type) == ("FAILED", _SETTLED, "status_failed")
        assert task.error_details["cause"]["proof"] == "runtime_terminal"
        assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == "cancelled", "运行账终态原样保留"
        assert _index_active(manager, run_id) == 0 and pending_closeout(task) is None
    assert _runtime_event_count(scoped, "closeout_blocked") == 0
    if entry == "tick":
        assert registry.hard_snapshot() == [], "全程没有入站流量，也没有把残留当成唤醒硬事实"
    assert not reconciler._orphan_owners and not reconciler._orphan_settle_after, "走完即出名单、不留续点"
    admitted = _owner_reservation(scoped)
    assert isinstance(admitted, oc.OwnerCapacityReservation), "名额从 50/50 恢复，新的创建可获准"
    assert oc.release_owner_reservation(admitted, manager=manager)


# LLM: 只剩孤儿残留的飞书 owner 没有唤醒硬事实；它的调度器孤儿回收还在多片续扫时，保留拍不得把实例逐出（否则续扫丢失、
#   残留继续占名额）。在途分片、已完成未收割的分片与已收割未走完的续扫都要保留；走完后同一保留拍照常逐出。
#   池、调度器、孤儿回收分片都是原实现；持久硬事实判定先用原实现核对为 False，再按 test_gateway_owner_retention 同口径替身成 False，
#   只让调度器孤儿回收状态决定去留。
@pytest.mark.parametrize("owner", ["feishu_user", "feishu_group"])
def test_retention_keeps_feishu_owner_while_orphan_reclaim_is_in_flight(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.gateway_parts.owner_retention import release_idle_owner_agents
    from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool
    from agent_py_agent.agent.owner_scoped_pool import shared_active_owner_registry

    identity = _scoped_identity(owner)
    base = _gateway_base(tmp_path)
    pool = _owner_pool(base)
    scoped = pool.get(identity)
    root = _derived_roots(f"srun_{uuid.uuid4().hex}")[0]
    zombies = [_production_zombie(scoped, root, index) for index in range(_OWNER_CAP)]
    assert discovery._owner_has_hard_facts(Path(scoped.home_paths.owner_home_dir)) is False, "只剩孤儿残留"
    monkeypatch.setattr(discovery, "_owner_has_hard_facts", lambda _home: False)
    registry = shared_active_owner_registry(base)
    registry.record(identity)
    scheduler = _gateway(scoped)
    supervisor = SimpleNamespace(
        _base_agent=SimpleNamespace(config=AgentConfig(owner_agent_idle_seconds=_IDLE_SECONDS)), _owner_pool=pool,
        _registry=registry, _active_threads_for_owner=lambda _identity: 0, _curator_inflight={},
        _owner_schedulers={id(scoped): scheduler},
    )
    key = _owner_key(identity)
    slot = conversation_runtime._ORPHAN_RECLAIM_SLOT

    scheduler._reclaim_orphaned_attempts(now=time.time(), deadline=time.monotonic() + 0.25)
    future = scheduler._orphan_reclaim_future
    assert future is not None
    time.sleep(_IDLE_SECONDS * 2)
    assert [candidate[0] for candidate in pool.idle_candidates(_IDLE_SECONDS)] == [key]
    assert release_idle_owner_agents(supervisor) == 0 and pool.peek(identity) is scoped, "分片在途不逐出"
    future.result(timeout=120)
    assert slot.acquire(timeout=30)
    slot.release()
    assert release_idle_owner_agents(supervisor) == 0 and pool.peek(identity) is scoped, "分片已完成未收割不逐出"
    scheduler._reclaim_orphaned_attempts(now=time.time(), deadline=time.monotonic() + 0.25)
    assert scheduler._orphan_reclaim_future is None and scheduler._orphan_reclaim_sweep is not None
    assert 0 < oc.owner_active_count(scoped.subagents) < _OWNER_CAP
    assert release_idle_owner_agents(supervisor) == 0 and pool.peek(identity) is scoped, "续扫未走完不逐出"
    assert registry.snapshot() == [identity] and id(scoped) in supervisor._owner_schedulers

    _gateway_reclaim(scheduler)
    assert all(scoped.subagents.load(run_id).error_code == _SETTLED for run_id in zombies)
    assert scheduler._orphan_reclaim_future is None and scheduler._orphan_reclaim_sweep is None
    assert release_idle_owner_agents(supervisor) == 1, "续扫走完后照常逐出"
    assert pool.peek(identity) is None and not supervisor._owner_schedulers and registry.snapshot() == []


# LLM: 生产 Gateway 走 tick_owner_retirement（主拍扫描 → 退役执行器取证 → 主拍摘除 → 执行器关闭）。50 条残留超出小目录窗口，
#   取证走待唤醒索引，原实现判可退（SETTLED），只有调度器孤儿回收状态能挡住退役：取证后才开始的分片在摘除前复核时挡住；
#   扫描时分片在途、已完成未收割、续扫未完都跳过；走完后照常退役。首片在结清处挂起，在途状态确定可断言。
@pytest.mark.parametrize("owner", ["feishu_user", "feishu_group"])
def test_production_owner_retirement_keeps_feishu_owner_until_orphan_reclaim_completes(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.gateway_parts import owner_retention
    from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool
    from agent_py_agent.agent.owner_scoped_pool import shared_active_owner_registry
    from agent_py_agent.agent.subagents.services import lifecycle_runner_attempts as attempts

    identity = _scoped_identity(owner)
    base = _gateway_base(tmp_path)
    pool = _owner_pool(base)
    scoped = pool.get(identity)
    root = _derived_roots(f"srun_{uuid.uuid4().hex}")[0]
    zombies = [_production_zombie(scoped, root, index) for index in range(_OWNER_CAP)]

    # Gateway 唤醒发现周期性核这个 owner（顺带刷新退役取证要用的待唤醒索引回执）：只剩孤儿残留、没有硬事实。
    #   放在旁线程读：任务账续扫按线程记账，同线程整圈后 60 秒内只回“未知”。
    def wake_discovery_sees_no_hard_facts() -> bool:
        seen: list[object] = []
        reader = threading.Thread(target=lambda: seen.append(
            discovery._owner_has_hard_facts(Path(scoped.home_paths.owner_home_dir))))
        reader.start()
        reader.join(60)
        return seen == [False]
    assert wake_discovery_sees_no_hard_facts()
    registry = shared_active_owner_registry(base)
    registry.record(identity)
    scheduler = _gateway(scoped)
    supervisor = SimpleNamespace(
        _base_agent=SimpleNamespace(config=AgentConfig(owner_agent_idle_seconds=_IDLE_SECONDS)), _owner_pool=pool,
        _managed_owner_pool=None, _registry=registry, _active_threads_for_owner=lambda _agent_id: False,
        _curator_inflight={}, _owner_schedulers={id(scoped): scheduler}, _next_owner_retire_at=0.0,
    )
    readiness, original_readiness = [], discovery.owner_retirement_readiness
    monkeypatch.setattr(discovery, "owner_retirement_readiness",
                        lambda home, **kwargs: readiness.append(original_readiness(home, **kwargs)) or readiness[-1])
    release, original_settle = threading.Event(), attempts.settle_orphaned_running_run

    def held_settle(*args, **kwargs):
        assert release.wait(60)
        return original_settle(*args, **kwargs)
    monkeypatch.setattr(attempts, "settle_orphaned_running_run", held_settle)

    def tick(*, scan: bool = True) -> None:
        if scan:
            supervisor._next_owner_retire_at = 0.0
        owner_retention.tick_owner_retirement(supervisor, slow_seconds=60)

    def drain() -> None:
        while supervisor._owner_retire_maintenance.future is not None:
            supervisor._owner_retire_maintenance.future.result(timeout=60)
            tick(scan=False)

    def kept(reason: str) -> None:
        assert supervisor._owner_retire_maintenance.future is None, reason
        assert pool.peek(identity) is scoped and id(scoped) in supervisor._owner_schedulers, reason
        assert registry.snapshot() == [identity], reason

    try:
        time.sleep(_IDLE_SECONDS * 2)
        tick()
        assert supervisor._owner_retire_maintenance.checking, "空闲且无孤儿回收：进入退役取证"
        supervisor._owner_retire_maintenance.future.result(timeout=60)
        assert readiness == [discovery.OwnerRetirementState.SETTLED], "只剩孤儿残留时原取证判可退"
        scheduler._reclaim_orphaned_attempts(now=time.time(), deadline=time.monotonic() + 0.25)
        future = scheduler._orphan_reclaim_future
        assert future is not None and not future.done()
        tick(scan=False)
        drain()
        kept("取证后才开始的分片在摘除前复核时挡住退役")

        tick()
        assert not future.done()
        kept("扫描时分片在途不退役")
        release.set()
        future.result(timeout=120)
        slot = conversation_runtime._ORPHAN_RECLAIM_SLOT
        assert slot.acquire(timeout=30)
        slot.release()
        assert scheduler._orphan_reclaim_future is future
        tick()
        kept("分片已完成未收割不退役")
        scheduler._reclaim_orphaned_attempts(now=time.time(), deadline=time.monotonic() + 0.25)
        assert scheduler._orphan_reclaim_future is None and scheduler._orphan_reclaim_sweep is not None
        assert 0 < oc.owner_active_count(scoped.subagents) < _OWNER_CAP
        tick()
        kept("续扫未走完不退役")
        assert readiness == [discovery.OwnerRetirementState.SETTLED], "忙时扫描即跳过，不再取证"

        _gateway_reclaim(scheduler)
        assert all(scoped.subagents.load(run_id).error_code == _SETTLED for run_id in zombies)
        assert scheduler._orphan_reclaim_future is None and scheduler._orphan_reclaim_sweep is None
        assert wake_discovery_sees_no_hard_facts()
        tick()
        drain()
        assert readiness[-1] is discovery.OwnerRetirementState.SETTLED
        assert pool.peek(identity) is None and not supervisor._owner_schedulers and registry.snapshot() == [], \
            "续扫走完后照常退役"
    finally:
        release.set()
        owner_retention.shutdown_owner_retirement(supervisor)


# LLM: create_subagents 原绑定把每个子代理挂进父会话活动链接；同一会话 40 个运行账已 cancelled 的僵尸超过 /status 单次核读上限，
#   原 FAILED 收口与运行账终态冲突被拒、交付被跳过，链接永不退出、/status 一直证据不完整。结清后必须逐个交付：链接退出、
#   父会话收到唤醒、没有 closeout_blocked，/status 恢复正常。local/main 与飞书 owner 同一断言。
@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_orphan_settlement_retires_bound_task_links_wakes_parent_and_restores_status(tmp_path, owner):
    from agent_py_agent.agent.gateway_parts.control_service import (
        _STATUS_VIEW_MAX_TASK_LINKS,
        GatewayControlScope,
        build_gateway_status_snapshot,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config

    agent = _agent(tmp_path, owner)
    manager, store = agent.subagents, agent.conversation_store
    thread, chat_id, actor = _feishu_origin(agent, owner)
    root = f"gwreq-msg-{uuid.uuid4().hex}"
    children = [_production_zombie(agent, root, index, thread_id=thread.thread_id) for index in range(_BOUND_CHILDREN)]
    assert _BOUND_CHILDREN > _STATUS_VIEW_MAX_TASK_LINKS
    assert set(store.threads.load(thread.thread_id).active_task_ids) == set(children)
    paths = gateway_paths_from_root(tmp_path / "spool")
    for folder in (paths.inbox, paths.processing, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)

    # 函数用途: 按 Gateway 原入口读本会话 /status：宿主配置是 local/main，scoped owner 走已认证 owner 解析。
    def status():
        return build_gateway_status_snapshot(
            paths, GatewayControlScope(actor, "feishu", chat_id), AgentConfig(my_agent_home=str(tmp_path / "home")),
            tmp_path / "home", owner_identity_from_config(agent.config))

    result, coverage = status()
    assert (coverage, result["error_code"], result["coverage_gaps"]) == (
        "unknown", "CONVERSATION_STATUS_COVERAGE_UNKNOWN", ["STATUS_TASK_LINKS_UNSETTLED"])

    _gateway_reclaim(_gateway(agent))

    assert not set(store.threads.load(thread.thread_id).active_task_ids), "全部 TaskLink 退出活动集"
    for run_id in children:
        task = manager.load(run_id)
        assert (task.status, task.error_code) == ("FAILED", _SETTLED) and pending_closeout(task) is None
        assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == "cancelled", "运行账终态原样保留"
        assert store.wakes.delivery_receipt(thread.thread_id, f"subagent-finished:{run_id}:FAILED") == "pending"
    assert _runtime_event_count(agent, "closeout_blocked") == 0
    result, coverage = status()
    assert coverage == "partial" and result["ok"] is True and "coverage_gaps" not in result
    assert result["task_status"]["state"] == "idle"


# LLM: 运行账已按完成收口（done）的残留按 DONE 补投影（未经核验、无失败码），不能被孤儿回收改判 FAILED；
#   cancelled/failed 仍按 FAILED + 原因码。三种终态混排到 50/50，运行账一律原样保留、逐个交付父级且没有 closeout_blocked。
@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_runtime_done_orphans_settle_done_and_every_terminal_shape_delivers(tmp_path, owner):
    agent = _agent(tmp_path, owner)
    manager, store = agent.subagents, agent.conversation_store
    thread, _chat_id, _actor = _feishu_origin(agent, owner)
    root = _derived_roots(f"srun_{uuid.uuid4().hex}")[0]
    shapes = ("done", "cancelled", "failed")
    runs = {_production_zombie(agent, root, index, thread_id=thread.thread_id, runtime_status=shapes[index % 3]):
            shapes[index % 3] for index in range(_OWNER_CAP)}
    assert {manager.load(run_id).status for run_id in runs} == {"RUNNING"}
    assert oc.owner_active_count(manager) == _OWNER_CAP

    _gateway_reclaim(_gateway(agent))

    links = set(store.threads.load(thread.thread_id).active_task_ids)
    for run_id, runtime_status in runs.items():
        task = manager.load(run_id)
        assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == runtime_status
        if runtime_status == "done":
            assert (task.status, task.error_code, task.failure_type, task.verification_status) == (
                "DONE", "", "", "UNVERIFIED")
        else:
            assert (task.status, task.error_code, task.failure_type) == ("FAILED", _SETTLED, "status_failed")
            assert task.error_details["cause"]["runtime_run_status"] == runtime_status
        assert run_id not in links and _runner_retry_reason(task, 3) == "" and pending_closeout(task) is None
        assert store.wakes.delivery_receipt(thread.thread_id, f"subagent-finished:{run_id}:{task.status}") == "pending"
    assert _runtime_event_count(agent, "closeout_blocked") == 0
    assert oc.owner_active_count(manager) == 0


# LLM: 真实冲突照常拦下：创建锁内读到的运行账终态（done）到收口时已不成立（运行账是 cancelled）。孤儿收口在写投影前被拒：
#   不改写运行账、不交付父级、投影仍 RUNNING 并占名额、静默期不重置，落一条带原因的 closeout_blocked；收口层的同一核对
#   （窄窗口与 WAL 重放的兜底）同样判冲突。下一轮按新读到的终态重新证明即一致收口。普通 runner 结果的终态冲突见真 worker 用例。
@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_orphan_settlement_with_stale_observed_runtime_status_is_still_a_conflict(tmp_path, owner):
    from agent_py_agent.agent.subagents.services.lifecycle_runner_attempts import (
        _orphan_settlement_params,
        _orphaned_running_proof,
        settle_orphaned_running_run,
    )
    from agent_py_agent.agent.subagents.services.runtime_closeout import (
        settle_runtime_run_for_result,
    )

    agent = _agent(tmp_path, owner)
    manager, store = agent.subagents, agent.conversation_store
    thread, _chat_id, _actor = _feishu_origin(agent, owner)
    run_id = _production_zombie(agent, _derived_roots(f"srun_{uuid.uuid4().hex}")[0], 0,
                                thread_id=thread.thread_id, runtime_status="cancelled")
    cause = _orphaned_running_proof(manager, manager.load(run_id), now=time.time(), stale_after_seconds=60)
    assert cause is not None and cause["runtime_run_status"] == "cancelled"
    stale = _orphan_settlement_params(run_id, {**cause, "runtime_run_status": "done", "runtime_attempt_status": "done"})
    assert (stale.status, stale.observed_run_status) == ("DONE", "done")

    manager.runner_result.record_runner_result(stale)

    task = manager.load(run_id)
    assert task.status == "RUNNING" and pending_closeout(task) is None
    assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == "cancelled"
    assert run_id in set(store.threads.load(thread.thread_id).active_task_ids)
    assert store.wakes.delivery_receipt(thread.thread_id, f"subagent-finished:{run_id}:DONE") == ""
    path = runtime_db_path(Path(agent.home_paths.owner_home_dir))
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
        blocked = [json.loads(row[0]) for row in connection.execute(
            "SELECT payload_json FROM runtime_events WHERE event_type='closeout_blocked' ORDER BY seq")]
    assert [(item["reason"], item["conflict"]) for item in blocked] == [(
        "runner_result_conflict", "ignored orphan settlement: runtime run status changed from done to cancelled")]
    assert oc.owner_active_count(manager) == 1
    backstop = settle_runtime_run_for_result(manager.runtime_db, task, stale, None)
    assert (backstop["state"], backstop["reason"], backstop["observed_run_status"]) == (
        "conflict", "observed_run_status_changed", "cancelled")
    assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == "cancelled"

    assert settle_orphaned_running_run(manager, run_id, stale_after_seconds=60) == "runtime_terminal"
    task = manager.load(run_id)
    assert (task.status, task.error_code) == ("FAILED", _SETTLED)
    assert manager.runtime_db.agent_run_for_run_id(run_id)["status"] == "cancelled"
    assert run_id not in set(store.threads.load(thread.thread_id).active_task_ids)
    assert store.wakes.delivery_receipt(thread.thread_id, f"subagent-finished:{run_id}:FAILED") == "pending"
    assert _runtime_event_count(agent, "closeout_blocked") == 1 and oc.owner_active_count(manager) == 0


# ---------------------------------------------------------------- Part 4：/status 残留占槽


def _subagent_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.startswith("后台子代理：")]
    assert len(lines) == 1, text
    return lines[0]


# 函数用途: 按 origin/main 原格式逐字拼出残留为 0 时的后台子代理行。
def _original_line(facts: dict) -> str:
    root_limit, owner_limit = facts["root_subagent_limit"], facts["owner_subagent_limit"]
    return (f"后台子代理：运行 {facts['subagent_running']}；等待/受阻 {facts.get('subagent_waiting', 0)}"
            f"（待输入 {facts.get('subagent_waiting_input', 0)}）；每根上限 {root_limit or '不限'}；"
            f"用户上限 {owner_limit or '不限'}")


@pytest.mark.parametrize("owner", ["local_main", "feishu_user"])
def test_status_shows_unsupervised_residual_and_returns_to_original_text(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.conversation.agent_activity import open_readonly_subagent_activity

    agent = _agent(tmp_path, owner)
    manager, store = agent.subagents, agent.conversation_store
    source = store.threads.get_or_create({"channel": "feishu", "channel_user_id": "ou_synthetic",
        "channel_conversation_id": "oc_synthetic", "canonical_user_id": "ou_synthetic",
        "owner_id": agent.home_paths.owner_id, "owner_home": str(agent.home_paths.owner_home_dir)})
    scope = SimpleNamespace(channel="feishu", user_id="ou_synthetic", resolved_owner=agent.home_paths.owner_id)

    def facts_both_ways():
        live = im_task_status_facts(agent, source, scope)
        snapshot = snapshot_im_task_status(agent.home_paths, agent.config, store,
                                           open_readonly_subagent_activity(Path(manager.workspace)), source, scope)
        assert live == snapshot
        return live

    clean = facts_both_ways()
    assert "subagent_unsupervised_residual" not in clean
    clean_text = render_conversation_task_status(ConversationTaskStatus(im_task_status=clean))
    assert _subagent_line(clean_text) == _original_line(clean)

    root = _derived_roots(f"srun_{uuid.uuid4().hex}")[0]
    zombies = [_production_zombie(agent, root, index) for index in range(_OWNER_CAP)]
    _age_index(manager)
    _observed_for(monkeypatch, manager)
    _sweep(manager)
    assert _residual(manager)["active_runs"] == _OWNER_CAP, "RF-W8 维护只标记、不释放"
    flagged = facts_both_ways()
    assert flagged["subagent_unsupervised_residual"] == _OWNER_CAP and flagged["subagent_running"] == 0
    line = _subagent_line(render_conversation_task_status(ConversationTaskStatus(im_task_status=flagged)))
    assert line == _original_line(flagged) + f"（其中异常残留占槽 {_OWNER_CAP}）"

    _gateway_reclaim(_gateway(agent))
    assert all(manager.load(run_id).error_code == _SETTLED for run_id in zombies)
    _sweep(manager)
    assert _residual(manager)["active_runs"] == 0
    healed = facts_both_ways()
    assert healed == clean, "残留清零后 /status 事实与原样一致"
    healed_text = render_conversation_task_status(ConversationTaskStatus(im_task_status=healed))
    assert healed_text == clean_text and _subagent_line(healed_text) == _original_line(healed)


def test_status_residual_reader_never_breaks_status(tmp_path):
    from agent_py_agent.agent.contracts.owner_capacity_residual import (
        OWNER_CAPACITY_DATABASE_NAME,
        owner_capacity_directory,
    )
    from agent_py_agent.agent.conversation.im_task_status import _unsupervised_capacity_residual

    workspace = tmp_path / "owner-workspace"
    home = SimpleNamespace(owner_workspace_dir=workspace)
    assert _unsupervised_capacity_residual(home) == 0 and not workspace.exists(), "容量库未建时不展示、也不建库"
    database = owner_capacity_directory(workspace) / OWNER_CAPACITY_DATABASE_NAME
    database.parent.mkdir(parents=True, mode=0o700)
    os.chmod(workspace, 0o700)
    database.write_bytes(b"not a sqlite database" * 64)
    os.chmod(database, 0o600)
    assert _unsupervised_capacity_residual(home) == 0
    for facts in ({"subagent_unsupervised_residual": 0}, {"subagent_unsupervised_residual": True},
                  {"subagent_unsupervised_residual": "3"}, {}):
        facts.update(subagent_running=1, subagent_waiting=0, subagent_waiting_input=0, root_subagent_limit=8,
                     owner_subagent_limit=50)
        line = _subagent_line(render_conversation_task_status(ConversationTaskStatus(im_task_status=facts)))
        assert line == _original_line(facts)
