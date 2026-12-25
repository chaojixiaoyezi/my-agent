"""G170 突然断电演练（前半）：受理未执行、模型思考中、双用户并发。"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.tests.support.g170_kill_drill import (
    G170GatewayHarness,
    G170MockLLMServer,
    default_three_users,
    wait_for_hook_file,
)

pytestmark = pytest.mark.slow  # 真网关反复杀掉再起，一条四五十秒


def test_g170_kill_after_accepted_before_execution(tmp_path: Path) -> None:
    """场景 1：消息刚受理（202 入队）、还没开始执行时 kill -9，重启后全量核对。"""
    users = default_three_users("g170-s1")
    mock_llm = G170MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G170GatewayHarness(tmp_path=tmp_path, scenario="s1_pre_claim", mock_llm=mock_llm, users=users)
    try:
        marker = "TOK_S1_PRE_CLAIM_TARGET"
        ready_file = tmp_path / "s1_pre_claim.ready"
        harness.start(hook_mode="pre_claim", hook_marker=marker, hook_ready_file=ready_file)
        harness.seed_three_users_baseline()

        harness.ask(users[1], f"受理后未执行即断电 {marker}", marker)
        wait_for_hook_file(ready_file, timeout=30.0)
        harness.kill_9()

        harness.restart_and_verify_all(expect_post_restart_user=users[2])
    finally:
        harness.stop_gracefully()
        mock_llm.close()


def test_g170_kill_while_model_thinking(tmp_path: Path) -> None:
    """场景 2：模型正在思考（假模型睡 3 秒，第 1 秒 kill -9），重启后全量核对。"""
    users = default_three_users("g170-s2")
    mock_llm = G170MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G170GatewayHarness(tmp_path=tmp_path, scenario="s2_thinking", mock_llm=mock_llm, users=users)
    try:
        harness.start()
        harness.seed_three_users_baseline()

        marker = "TOK_S2_THINKING_TARGET"
        harness.ask(users[0], f"SLOW_3S 模型思考中断电 {marker}", marker)
        mock_llm.wait_for_prompt_entered(marker, timeout=30.0)
        time.sleep(1.0)
        harness.kill_9()

        harness.restart_and_verify_all(expect_post_restart_user=users[1])
    finally:
        harness.stop_gracefully()
        mock_llm.close()


def test_g170_kill_during_two_users_concurrent(tmp_path: Path) -> None:
    """场景 5：两个人同时在跑模型时 kill -9，重启后全量核对。"""
    users = default_three_users("g170-s5")
    mock_llm = G170MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G170GatewayHarness(tmp_path=tmp_path, scenario="s5_concurrent", mock_llm=mock_llm, users=users)
    try:
        harness.start()
        harness.seed_three_users_baseline()

        tok_bob = "TOK_S5_CONCURRENT_BOB"
        tok_carol = "TOK_S5_CONCURRENT_CAROL"
        errors: list[BaseException] = []

        def _submit(user, tok):
            try:
                harness.ask(user, f"SLOW_3S 并发执行断电 {tok}", tok)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_submit, args=(users[1], tok_bob))
        t2 = threading.Thread(target=_submit, args=(users[2], tok_carol))
        t1.start()
        t2.start()
        t1.join(timeout=20.0)
        t2.join(timeout=20.0)
        assert not errors, f"并发提交失败: {errors}"

        mock_llm.wait_for_concurrent_slow((tok_bob, tok_carol), timeout=30.0)
        time.sleep(0.5)
        harness.kill_9()

        harness.restart_and_verify_all(expect_post_restart_user=users[0])
    finally:
        harness.stop_gracefully()
        mock_llm.close()
