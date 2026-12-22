"""监控通知“加急”和“通知机器人转告”的共用测试环境。

监控账、调度、后台执行、会话和提醒都是生产实现；只替换模型、投递服务、找人和使用权（W1、W2 的部分）。
投递服务替身守宿主投递的合同：同一投递键只发一次、每种加急只打一次，再次投递交还同一份回执。
"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

from agent_py_agent.agent.adapter import feishu_people
from agent_py_agent.agent.adapter.feishu_people import PeopleResolution, Person, PersonProblem
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.channels import (
    URGENT_KINDS,
    DeliveryReceipt,
    FakeDeliveryService,
    UrgentOutcome,
    supports_transcript_delivery,
)
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery.registry import (
    NOTIFY_CHANNEL,
    ChannelAdapterRegistry,
    ChannelCapabilities,
)
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_group_authorization import grant_synthetic_group_monitor_capability
from agent_py_agent.tests.test_scheduler_runtime import _Backend

OWNERS = ("feishu-user", "feishu-group", "tui-admin")
CREATOR = {"feishu-user": "ou_creator", "feishu-group": "ou_creator", "tui-admin": "ou_admin"}
# 通知实际到达的地址：单聊是本人，群是群聊，TUI 管理员是他绑定的飞书私聊。
TARGET = {"feishu-user": "ou_creator", "feishu-group": "oc_team", "tui-admin": "ou_admin"}
PHONE, MAIL, MEMBER = "13800001234", "li.si@example.com", "@_user_1"
PEOPLE = {PHONE: ("on_zhang", "张三"), MAIL: ("on_li", "李四"), MEMBER: ("on_wang", "王五")}


class Transport(FakeDeliveryService):
    """宿主投递服务的替身：记录真正发出的消息和真正打出的加急。"""

    def __init__(self, *, notify=True):
        super().__init__()
        able = ChannelCapabilities(proactive=True, urgent=URGENT_KINDS)
        self.registry = ChannelAdapterRegistry()
        self.registry.register_adapter("feishu", SimpleNamespace(), capabilities=able)
        if notify:
            self.registry.register_adapter(NOTIFY_CHANNEL, SimpleNamespace(), capabilities=able)
        self.calls, self.messages, self.rings, self.receipts = [], [], [], {}
        # target -> 这次投递的回执字段或异常；(channel, kind) -> 提供方对加急的答复。
        self.refusals, self.ring_answers = {}, {}

    def declares_channel(self, channel):
        return channel in ("feishu", NOTIFY_CHANNEL)

    declared_proactive = supports_proactive = declares_channel

    def deliver(self, context, envelope):
        self.calls.append((context, envelope))
        fields = {"channel": context.channel, "target": context.target, "content": envelope.content,
                  "thread_id": context.thread_id, "task_id": context.task_id}
        if supports_transcript_delivery(context.channel):
            return DeliveryReceipt(**fields, delivery_status="not_applicable")
        if context.idempotency_key in self.receipts:
            return self.receipts[context.idempotency_key]
        refusal = self.refusals.get(context.target)
        if isinstance(refusal, Exception):
            raise refusal
        if refusal is not None:
            return DeliveryReceipt(**fields, **refusal, urgent=tuple(UrgentOutcome(kind, "not_sent") for kind in envelope.urgent))
        self.messages.append((context.channel, context.target, envelope.content))
        outcomes = []
        for kind in envelope.urgent:
            self.rings.append((context.channel, context.target, kind, envelope.urgent_people))
            outcomes.append(self.ring_answers.get((context.channel, kind), UrgentOutcome(kind, "confirmed")))
        receipt = DeliveryReceipt(**fields, delivery_status="sent", receipt_id=f"receipt-{len(self.messages)}", urgent=tuple(outcomes))
        self.receipts[context.idempotency_key] = receipt
        return receipt

    def texts(self, channel="feishu"):
        return [content for name, _target, content in self.messages if name == channel]


class Senders:
    """真实工位；测试在断言前等它们把已经交出去的转告发完，不靠睡眠。"""

    def __init__(self):
        self.pool, self.futures = DurableDaemonThreadPoolExecutor(max_workers=2, thread_name_prefix="test-people"), []

    def submit(self, *args):
        self.futures.append(self.pool.submit(*args))
        return self.futures[-1]

    def settle(self):
        while self.futures:
            self.futures.pop(0).result(timeout=60)


class Access:
    """使用权替身：记下是以谁的身份核对的。"""

    def __init__(self):
        self.reason, self.askers = "", []

    def __call__(self, agent):
        actor = agent._current_run_params.host_channel_actor
        self.askers.append(actor.actor_id if actor is not None else None)
        return not self.reason, self.reason


def _resolve(lookups):
    def resolve_people(_agent, refs):
        lookups.append(tuple(refs))
        found = tuple(Person(*PEOPLE[ref], source="test") for ref in refs if ref in PEOPLE)
        return PeopleResolution(found, tuple(PersonProblem(ref, "FEISHU_NOTIFY_PERSON_NOT_FOUND", "查不到这个人")
                                             for ref in refs if ref not in PEOPLE))
    return resolve_people


def reach_case(tmp_path, monkeypatch, owner, *, notify=True, enable_tools=False, bots=None):
    """一个用户空间：飞书单聊用户、飞书群，或在 TUI 里并绑定了飞书的管理员。给出 bots（两个机器人的凭据）时用真实投递服务。"""
    owners = {"feishu-user": ("user", "ou_creator"), "feishu-group": ("group", "oc_team")}
    settings = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_tools=enable_tools,
                           enable_plugins=False, orphan_supervision_interval_seconds=0, **(bots or {}))
    if owner in owners:
        kind, identifier = owners[owner]
        settings = replace(settings, my_agent_owner_provider="feishu", my_agent_owner_kind=kind, my_agent_owner_id=identifier)
    agent = SimpleAgent(settings, tmp_path)
    agent._capability_config_runtime_snapshot = SimpleNamespace(config=CapabilityConfig())
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.backend = _Backend()
    transport = agent.delivery_service if bots else Transport(notify=notify)
    agent.delivery_service = transport
    lookups, access, senders = [], Access(), Senders()
    monkeypatch.setattr(feishu_people, "resolve_people", _resolve(lookups))
    monkeypatch.setattr(feishu_people, "notify_access", access)
    monkeypatch.setattr(notice_reach, "_SENDERS", senders)
    chat = {"feishu-user": "oc_direct", "feishu-group": "oc_team"}.get(owner, "")
    source = _thread(agent, tmp_path, "tui" if owner == "tui-admin" else "feishu",
                     "local" if owner == "tui-admin" else "ou_creator", chat or "local")
    actor = None if owner == "tui-admin" else actor_from_scope(agent, SimpleNamespace(
        channel="feishu", channel_user_id="ou_creator", channel_conversation_id=chat), source.thread_id, "reach-create")
    agent._current_run_params = SimpleNamespace(request_id="reach-create", task_id="", host_channel_actor=actor,
                                                task_attributes={"conversation_thread_id": source.thread_id})
    if owner == "feishu-group":
        grant_synthetic_group_monitor_capability(agent, actor, members={"ou_creator"})
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=transport)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": agent.conversation_store,
                                              "scheduler_service": agent.scheduler_service})
    case = SimpleNamespace(agent=agent, owner=owner, source=source, transport=transport, lookups=lookups, access=access,
                           senders=senders, scheduler=scheduler, runtime=runtime, repo=agent.scheduler_repository,
                           tool=ScheduleTool(agent), root=tmp_path)
    case.delivery = {"mode": "origin"}
    if owner == "tui-admin":
        case.delivery = {"mode": "bound", "targets": [_bound_feishu(case)]}
    return case


def _thread(agent, tmp_path, channel, user, conversation):
    home = agent.home_paths
    return agent.conversation_store.threads.get_or_create({
        "canonical_user_id": user, "channel": channel, "channel_user_id": user, "channel_conversation_id": conversation,
        "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir), "cwd": str(tmp_path), "now": 900})


def _bound_feishu(case):
    from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity

    bind_admin_channel_identity(case.agent.home_paths.root, "feishu", "ou_admin", now=123)
    thread = _thread(case.agent, case.root, "feishu", "ou_admin", "oc_admin")
    rows = json.loads(case.tool.execute({"action": "delivery_targets"}).output)["delivery_targets"]
    row = next(row for row in rows if row["thread_id"] == thread.thread_id)
    return {"target_kind": "channel_binding", "binding_id": row["binding_id"]}


def schedule(case, action, **params):
    """调用监控工具，返回结果和解析后的输出。"""
    if action == "create":
        params = {"name": "库存检查", "description": "检查库存，发现异常时通知。", "prompt": "检查库存", "schedule_kind": "every",
                  "every_seconds": 600, **params}
    outcome = case.tool.execute({"action": action, **params})
    return outcome, json.loads(outcome.output)


def create(case, extras, **params):
    """按本用户空间能到达飞书的方式建一个监控。"""
    outcome, payload = schedule(case, "create", delivery={**case.delivery, **extras}, **params)
    assert outcome.ok, payload
    return case.repo.get_job(payload["job"]["job_id"])


def run_round(case, job, text="库存只剩 3 件", *, settle=True):
    """走完一轮：模型的最终回复是 text，然后等转告发完。"""
    case.agent.backend.generate = lambda *_args, **_kwargs: _response(text)
    current = case.repo.get_job(job["job_id"])
    now = max(float(current["next_run_at"]), 1000.0)
    case.agent.scheduler_service.enqueue_ready_runs(now=now)
    case.scheduler.tick(now=now)
    if settle:
        case.senders.settle()
    return latest(case, job)


def _response(text):
    from agent_py_agent.agent.backends.base import ModelResponse

    return ModelResponse(text=text, backend="scheduler-test")


def latest(case, job):
    rows, errors = case.repo.history(job_id=job["job_id"], limit=1)
    assert errors == []
    return rows[0] if rows else None


def attention(case, job):
    return case.repo.get_job(job["job_id"]).get("attention") or {}


def pending(case, job, event="people_notice"):
    return [row for row in attention(case, job).get("notices", ()) if row["event"] == event]


def heard(case):
    """创建人实际收到的监控提醒：发到飞书的，加上写进本机会话的。"""
    rows = case.agent.conversation_store.messages.recent(case.source.thread_id, limit=50)
    texts = case.transport.texts() + [row.content for row in rows if row.role == "assistant"]
    return [text for text in texts if text.startswith("监控「")]
