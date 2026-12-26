# LLM: 后到消息都在模型生成期间写进同一回合的真实邮箱；循环、认领、原生历史和会话库都是真的，只有供应商是替身。
# 模块用途: 用户连发几句时，每一句都要有答复，已经写完的答复不重写也不丢。
"""用户连发几句时，每一句都要有答复。"""
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.runtime.guidance import _UNANSWERED_NOTE
from agent_py_agent.agent.agent_core.tool_loop import background_public_receipt
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.tests.test_cli_run_conversation import _agent, _StaticBackend


# LLM: 与网关入口写入的条目同形；只在模型调用进行中写入，保证它赶上的是还没发出的那一稿。
# 函数用途: 模拟用户在答复生成期间又发来一句。
def _second_message(agent, text):
    thread = agent.conversation_store.threads.list()[0]
    agent.conversation_store.guidance.append_once({
        "target_type": "thread", "target_id": thread.thread_id, "message": text, "sender": "user",
        "priority": "normal", "delivery": "steer", "metadata": {"kind": "active_turn_user_input"},
    }, dedupe_key=text)


# LLM: 脚本每步给出模型响应和生成期间到达的下一句；记录每次真实出站消息供核对先后。
# 类用途: 可在生成期间收到用户消息的供应商替身。
class _Backend(_StaticBackend):
    def __init__(self, agent, steps):
        super().__init__()
        self.agent, self.steps, self.sent = agent, steps, []

    def generate(self, prompt, on_chunk=None, tools=None, messages=None, **kwargs):
        response, arrives = self.steps[self.calls]
        self.calls += 1
        self.sent.append(list(messages or []))
        if arrives:
            _second_message(self.agent, arrives)
        return ModelResponse(backend=self.name, **response)


def _run(tmp_path, steps, *, tools=True):
    agent = _agent(tmp_path)
    agent.config = replace(agent.config, enable_tools=tools)
    agent.backend = _Backend(agent, steps)
    result = agent.run("先写一篇短文", source="cli_run", save=False)
    thread = agent.conversation_store.threads.list()[0]
    rows = agent.conversation_store.messages.recent(thread.thread_id, limit=0)
    return agent.backend, result, [row.content for row in rows if row.role == "assistant"]


def _wire(messages):
    return [(row["role"], str(row["content"])) for row in messages]


@pytest.mark.parametrize("tools", [True, False])
@pytest.mark.parametrize("later", [("另外 3+4 等于几",), ("另外 3+4 等于几", "再报一下日期")])
def test_every_finished_answer_is_sent(tmp_path, later, tools):
    texts = ["短文正文 Cedar47", "答案是 7", "今天是周六"][:len(later) + 1]
    steps = [({"text": text}, arrives) for text, arrives in zip(texts, (*later, ""), strict=True)]
    backend, result, saved = _run(tmp_path, steps, tools=tools)
    expected = "\n\n".join(texts)
    assert (result.runtime_status, result.response, saved) == ("ok", expected, [expected])
    assert backend.calls == len(texts)
    wire = _wire(backend.sent[-1])
    places = [next(i for i, (role, content) in enumerate(wire) if role == who and text in content)
              for who, text in [pair for answer, question in zip(texts, later, strict=False)
                                for pair in (("assistant", answer), ("user", question))]]
    assert places == sorted(places)
    assert not any(_UNANSWERED_NOTE in content for _role, content in wire)


@pytest.mark.parametrize("draft", [
    {"text": "我先看看目录", "tool_use_blocks": [{"id": "look", "name": "list_files", "input": {"path": "."}}]},
    {"text": "短文写到一半", "truncated": True, "stop_reason": "max_tokens"},
])
def test_an_unfinished_answer_is_written_again_with_both_requests(tmp_path, draft):
    backend, result, saved = _run(tmp_path, [(draft, "另外 3+4 等于几"), ({"text": "短文正文 Cedar47，答案是 7"}, "")])
    assert (result.response, saved) == ("短文正文 Cedar47，答案是 7",) + (["短文正文 Cedar47，答案是 7"],)
    wire = _wire(backend.sent[-1])
    note = [i for i, (_role, content) in enumerate(wire) if _UNANSWERED_NOTE in content]
    question = [i for i, (role, content) in enumerate(wire) if role == "user" and "另外 3+4 等于几" in content]
    assert len(note) == 1 and len(question) == 1 and note[0] <= question[0]
    assert not any(role == "assistant" and draft["text"] in content for role, content in wire)


def test_a_background_report_is_written_again_together_with_the_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(background_public_receipt, "explicit_public_receipt_active", lambda _params: True)

    def report(public):
        return json.dumps({"schema": "background-result.v1", "internal_result": "查完了", "notification_intent": "publish",
                           "public_reply": public}, ensure_ascii=False)

    backend, result, saved = _run(tmp_path, [
        ({"text": report("巡检正常 Cedar47")}, "另外 3+4 等于几"), ({"text": report("巡检正常 Cedar47，答案是 7")}, ""),
    ])
    assert (result.response, saved) == ("巡检正常 Cedar47，答案是 7", ["巡检正常 Cedar47，答案是 7"])
    wire = _wire(backend.sent[-1])
    assert sum(_UNANSWERED_NOTE in content for _role, content in wire) == 1
    assert not any(role == "assistant" and "Cedar47" in content for role, content in wire)
