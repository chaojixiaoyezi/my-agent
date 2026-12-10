# LLM: 真实 SimpleAgent、会话存储、后台命令记录、完成唤醒登记与后台运行时；只把供应商传输换成脚本替身。
#   TUI（local/main）与飞书用户 owner 走同一条后台唤醒路径，参数化两次。
# 模块用途: 钉住后台命令完成唤醒的工作工具把已结束回合换代后，本片完成汇报照常交付，同根后续完成也照常领取。
"""Live P-1 (2026-12-09, :8420): the user's turn started ``sleep 100; echo X`` in the background and ended.
The completion wake ran, its first work tool continued the ended turn as a new execution generation (WP15:
root -> superseded, successor ``<root>-continue-<hash>``), and the wake then suppressed its own report as
``task_superseded``.  The persisted handover is unchanged here; only its readers must follow it."""
from __future__ import annotations

import itertools
import json
import re
import time

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.conversation import FakeDeliveryService, process_events
from agent_py_agent.agent.conversation.runtime import BackgroundMainAgentRuntime
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.tooling import process_registry as registry_module
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
from agent_py_agent.tests.test_process_session_store import _running
from agent_py_agent.tests.test_session_task_real_chain import _agent_config, _select_scripted_model

_ROOT = "gwreq-msg-bg-wake-root"
_REPORT = "后台命令已结束，输出 zz-bg-done。"
# owner 配置、线程渠道、调度器交给后台运行时的路由（TUI 实测 route='local'；飞书由绑定解析外发目标）。
_OWNERS = {
    "tui": ({}, "chat", "local"),
    "feishu": ({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                "my_agent_owner_id": "ou_bgwake"}, "feishu", "internal"),
}


# 类用途: 供应商传输替身：每个唤醒回合先用 read_file（会晋升任务的工作工具）读命令日志，拿到工具结果后再汇报。
class _Wire:
    def __init__(self, log_path) -> None:
        self.log_path = log_path
        self.tool_rounds = 0
        self.armed = False
        self._ids = itertools.count(1)

    # 函数用途: 替换 backends.http.post_json；探针照实回答，每个唤醒回合的首个业务请求调工具，其余收尾。
    def __call__(self, request) -> dict:
        payload = json.loads(json.dumps(request.payload))
        names = [str((row.get("function") or {}).get("name") or "") for row in payload.get("tools") or []]
        if names == ["my_agent_capability_probe"]:
            nonce = re.search(r"nonce ([0-9a-f]+)", json.dumps(payload, ensure_ascii=False))
            return self._reply(payload, None, ("my_agent_capability_probe", {"nonce": nonce.group(1) if nonce else ""}))
        if not self.armed:
            return self._reply(payload, _REPORT, None)
        assert "read_file" in names, names
        self.armed = False
        self.tool_rounds += 1
        return self._reply(payload, None, ("read_file", {"path": str(self.log_path)}))

    # 函数用途: 组装与 openai_compatible 线路同形的回复。
    def _reply(self, payload, text, call) -> dict:
        message: dict = {"role": "assistant", "content": text}
        if call is not None:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call_bg_{next(self._ids)}", "type": "function",
                "function": {"name": call[0], "arguments": json.dumps(call[1], ensure_ascii=False)}}]}
        return {"id": f"chatcmpl-bg-{next(self._ids)}", "object": "chat.completion", "created": int(time.time()),
                "model": str(payload.get("model") or ""),
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if call else "stop"}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 20, "total_tokens": 1020}}


# 类用途: 一个 owner 的真实环境：用户回合已结束的根任务、两条绑定完成唤醒的后台命令、同款后台运行时。
class _Case:
    def __init__(self, tmp_path, monkeypatch, owner_kind: str) -> None:
        owner, channel, self.route = _OWNERS[owner_kind]
        config = _agent_config(tmp_path, **owner)
        self.agent = SimpleAgent(config, tmp_path / "root")
        _select_scripted_model(self.agent, config)
        log = tmp_path / "root" / "bg-command.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("zz-bg-done\n", encoding="utf-8")
        self.wire = _Wire(log)
        monkeypatch.setattr(http, "post_json", self.wire)
        self.store = self.agent.conversation_store
        owner_id = str(self.agent.home_paths.owner_id)
        peer = "ou_bgwake" if channel == "feishu" else owner_id
        self.thread_id = self.store.threads.get_or_create({
            "canonical_user_id": owner_id, "channel": channel, "channel_conversation_id": f"{channel}-bg-wake",
            "channel_user_id": peer}).thread_id
        task_root = self.agent.home_paths.owner_home_dir / "runs" / "bg-wake-root"
        (task_root / "output").mkdir(parents=True)
        (task_root / "work").mkdir()
        self.store.tasks.bind({"thread_id": self.thread_id, "task_id": _ROOT, "goal": "后台启动 sleep 并在结束后通知我",
                               "status": "active", "task_path": str(task_root)})
        # 用户回合正常收口（W16：plain-final 为 ok，TaskLink 完成，之后的完成事件才交付）。
        assert self.store.tasks.update_status({"task_id": _ROOT, "status": "completed"}) is not None
        monkeypatch.setattr(registry_module, "_process_instance_terminated", lambda *args: False)
        self.registry = registry_module.ProcessRegistry()
        monkeypatch.setattr(process_events, "process_registry", self.registry)
        self.agent.process_registry = self.registry
        self.authority = ProcessSessionStore(process_events._agent_process_root(self.agent))
        owner_home = str(self.agent.home_paths.owner_home_dir)
        records = {}
        for session_id in ("bg-first", "bg-second"):
            records[session_id] = _running(
                session_id,
                completion_target={"store_root": str(self.store.storage.root), "thread_id": self.thread_id,
                                   "task_id": _ROOT, "run_id": "run-root"},
                access_scope={"owner_id": owner_id, "conversation_id": self.thread_id, "owner_home": owner_home},
                execution_scope={"owner_home": owner_home, "thread_id": self.thread_id, "root_task_id": _ROOT,
                                 "run_id": "run-root", "attempt_id": "attempt-root"},
                handoff_confirmed=True)
            self.authority.write(records[session_id])
        self.runtime = BackgroundMainAgentRuntime(agent=self.agent, store=self.store, channels=FakeDeliveryService())

    # 函数用途: 让一条后台命令自然退出，经宿主同款收割登记完成唤醒并返回该唤醒。
    def exit_command(self, session_id: str):
        current = self.authority.load(session_id).record
        self.authority.write({**current, "status": "exited", "finished_at": 3.0, "exit_code": 0})
        assert process_events.reconcile_process_completions(self.agent) == 1
        signal, = self.store.wakes.pending(limit=0)
        return signal

    # 函数用途: 与调度器同形执行一次完成唤醒，并像调度器一样在本片结束后结案该唤醒。
    def run_wake(self, signal):
        self.wire.armed = True
        report = self.runtime.run_once({
            "thread_id": signal.thread_id, "task_id": signal.root_task_id, "reason": signal.reason,
            "route_channel": self.route, "route_target": "", "now": time.time(), "wake_signal": signal})
        self.store.wakes.mark_handled(signal.wake_signal_id, now=time.time())
        return report

    # 函数用途: 读取线程里有正文的公开消息。
    def public_texts(self) -> list[str]:
        return [row.content for row in self.store.messages.recent(self.thread_id, limit=0) if row.content]


# LLM: 唤醒自己的 read_file 把已结束的根回合换代（根持久为 superseded 并指向第一代，合同不变）；
#   这次换代不是“更新的用户请求取代了它”，本片的完成汇报必须进入会话，不能按 task_superseded 吞掉。
# 函数用途: 复现 live P-1：后台命令完成唤醒在 TUI 与飞书都交付一次完成汇报。
@pytest.mark.parametrize("owner_kind", sorted(_OWNERS))
def test_completion_wake_reports_after_its_own_work_tool_continues_the_ended_turn(tmp_path, monkeypatch, owner_kind):
    case = _Case(tmp_path, monkeypatch, owner_kind)
    signal = case.exit_command("bg-first")
    assert process_events.process_completion_delivery_state(case.agent, signal) == "ready"

    report = case.run_wake(signal)

    assert case.wire.tool_rounds == 1
    root = case.store.tasks.load(_ROOT)
    assert root.status == "superseded" and root.superseded_by_task_id.startswith(f"{_ROOT}-continue-")
    assert report.delivery_reason == "non_subagent_completion"
    assert report.delivery_status != "suppressed" and report.commit_kind in {"canonical_record", "external_delivery"}
    assert case.public_texts().count(_REPORT) == 1


# LLM: 第一条完成唤醒已把根换代并完成该代后，同一回合启动的第二条后台命令结束时，根的当前代次已完成，
#   这条完成事件仍可领取并交付；不能因为根记录写着 superseded 就当作根已失效直接结案。
# 函数用途: 钉住同一结束回合的多条后台命令都能各自交付一次完成汇报。
@pytest.mark.parametrize("owner_kind", sorted(_OWNERS))
def test_second_completion_of_a_continued_turn_is_still_delivered(tmp_path, monkeypatch, owner_kind):
    case = _Case(tmp_path, monkeypatch, owner_kind)
    case.run_wake(case.exit_command("bg-first"))
    assert case.store.tasks.load(_ROOT).status == "superseded"

    signal = case.exit_command("bg-second")
    assert process_events.process_completion_delivery_state(case.agent, signal) == "ready"
    report = case.run_wake(signal)

    assert report.delivery_reason == "non_subagent_completion" and report.delivery_status != "suppressed"
    assert case.public_texts().count(_REPORT) == 2
