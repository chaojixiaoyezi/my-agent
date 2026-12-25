"""网关正常停机时，正在写的子代理汇总不能丢；用户自己停掉的，重启后也不能又冒出来。

12-25 故障演练实测：12 位父代理正在汇总子代理的结果时正常停、起网关，12 份汇总一份都没有再来，也没有任何提示。
20261208.1 停机会等模型写完，一份不丢；后来停机改成立刻停，被打断的一轮记成取消，叫它起来的唤醒先被罚等 30 秒，
等待期间“未完任务”清点把取消的执行当成取消的任务，连唤醒一起结了案。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.tests.support.g184_feishu_parity import (
    CHAT_A_ID,
    USER_A_ID,
    G184FakeFeishuServer,
    G184FeishuHarness,
    G184MockLLMServer,
    last_user_text,
    latest_tool_result,
    llm_diag,
)

pytestmark = pytest.mark.slow  # 真网关、真适配器，停一次再起一次，一条约半分钟

_ASK, _SENT, _REPORT, _LATER = "RPT_SPAWN", "RPT_CHILDREN_SENT", "RPT_FINAL_REPORT_42", "停掉以后再问一句"


# LLM: 汇总那次模型调用停在半路，直到测试放行；停机和 /stop 都打在这一刻，不靠睡多久碰运气。
# 类用途: 派一个子代理、再汇总它的结果的假模型。
class _Model:
    def __init__(self) -> None:
        self.reporting, self.go_on = threading.Event(), threading.Event()
        self.reports = 0

    def __call__(self, payload: dict[str, Any], idx: int) -> dict[str, Any]:
        flat = "\n".join(str(m.get("content") or "") for m in payload.get("messages") or [])
        last = last_user_text(payload)
        if _LATER in last:
            return {"content": "RPT_LATER_OK"}
        if "SubAgent Runner Task" in flat:
            return {"content": "RPT_CHILD_DONE"}
        if latest_tool_result(payload) is not None:
            return {"content": _SENT}
        if _SENT in flat:
            self.reports += 1
            self.reporting.set()
            self.go_on.wait(20)
            return {"content": _REPORT}
        if _ASK in last:
            item = {"agent_name": "worker", "description": "执行测试子任务", "goal": "执行子任务并返回结果 42"}
            return {"tool_calls": [{"name": "create_subagents", "arguments": {"items": [item]}}]}
        return {"content": f"RPT_OTHER_{idx}"}


@pytest.fixture
def stack(tmp_path: Path):
    model, feishu = _Model(), G184FakeFeishuServer()
    llm = G184MockLLMServer(handler=model)
    llm.start()
    feishu.start()
    harness = G184FeishuHarness(tmp_path=tmp_path, scenario="report", mock_llm=llm, fake_feishu=feishu, enable_tools=True)
    try:
        harness.start_gateway(configure_users=((USER_A_ID, CHAT_A_ID),))
        harness.start_adapter()
        harness.push_feishu_event(text=f"请派子代理做件事 {_ASK}")
        assert model.reporting.wait(60), llm_diag(llm)
        yield harness, feishu, model
    finally:
        model.go_on.set()
        harness.stop_all()
        llm.close()
        feishu.close()


def _reports(feishu: G184FakeFeishuServer) -> int:
    return sum(_REPORT in str(e.get("text") or "") for e in feishu.outbound_messages())


def test_a_report_cut_off_by_an_ordinary_stop_arrives_after_the_restart(stack) -> None:
    harness, feishu, model = stack
    harness.stop_gateway()
    model.go_on.set()
    assert _reports(feishu) == 0
    harness.start_gateway(configure_users=())
    began = time.monotonic()
    feishu.wait_for_text(_REPORT, timeout=60)
    assert time.monotonic() - began < 25, "停机不是这条唤醒自己失败，不该罚等 30 秒"
    time.sleep(3)
    assert (_reports(feishu), model.reports) == (1, 2)


def test_a_report_the_person_stopped_stays_stopped_after_a_restart(stack) -> None:
    harness, feishu, model = stack
    stop = harness.push_feishu_event(text="/stop")
    assert feishu.wait_for_reply_to(stop, timeout=30)
    harness.stop_gateway()
    model.go_on.set()
    harness.start_gateway(configure_users=())
    later = harness.push_feishu_event(text=_LATER)
    assert feishu.wait_for_reply_to(later, timeout=60)
    time.sleep(40)  # 比旧的罚等 30 秒长：停掉的汇总若还排着队，这段时间里一定会再来
    assert (_reports(feishu), model.reports) == (0, 1)
