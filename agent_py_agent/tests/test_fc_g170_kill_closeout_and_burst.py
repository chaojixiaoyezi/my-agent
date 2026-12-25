"""G170 突然断电演练（后半）：收尾提交前、收尾提交后、连问 5 句刚答完即杀。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_py_agent.tests.support.g170_kill_drill import (
    G170GatewayHarness,
    G170MockLLMServer,
    default_three_users,
    wait_for_hook_file,
)

pytestmark = pytest.mark.slow  # 真网关反复杀掉再起，一条四五十秒


def test_g170_kill_closeout_before_commit(tmp_path: Path) -> None:
    """场景 3a：模型刚答完、正在收尾，停在规范终态提交之前 kill -9，重启后全量核对。"""
    users = default_three_users("g170-s3a")
    mock_llm = G170MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G170GatewayHarness(tmp_path=tmp_path, scenario="s3a_pre_commit", mock_llm=mock_llm, users=users)
    try:
        marker = "TOK_S3A_PRE_COMMIT_TARGET"
        ready_file = tmp_path / "s3a_pre_commit.ready"
        harness.start(hook_mode="pre_commit", hook_marker=marker, hook_ready_file=ready_file)
        harness.seed_three_users_baseline()

        harness.ask(users[2], f"收尾提交前断电 {marker}", marker)
        wait_for_hook_file(ready_file, timeout=30.0)
        harness.kill_9()

        harness.restart_and_verify_all(expect_post_restart_user=users[0])
    finally:
        harness.stop_gracefully()
        mock_llm.close()


def test_g170_kill_closeout_after_commit(tmp_path: Path) -> None:
    """场景 3b：模型刚答完、规范终态刚提交，发布投影之前 kill -9，重启后全量核对。"""
    users = default_three_users("g170-s3b")
    mock_llm = G170MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G170GatewayHarness(tmp_path=tmp_path, scenario="s3b_post_commit", mock_llm=mock_llm, users=users)
    try:
        marker = "TOK_S3B_POST_COMMIT_TARGET"
        ready_file = tmp_path / "s3b_post_commit.ready"
        harness.start(hook_mode="post_commit", hook_marker=marker, hook_ready_file=ready_file)
        harness.seed_three_users_baseline()

        harness.ask(users[1], f"收尾提交后发布前断电 {marker}", marker)
        wait_for_hook_file(ready_file, timeout=30.0)
        harness.kill_9()

        harness.restart_and_verify_all(expect_post_restart_user=users[2])
    finally:
        harness.stop_gracefully()
        mock_llm.close()


def test_g170_kill_after_five_consecutive_answers(tmp_path: Path) -> None:
    """场景 4：3 个人连续问 5 句刚答完立刻 kill -9（检索/历史/明细尚在主库排队未成组），重启后全量核对。"""
    users = default_three_users("g170-s4")
    mock_llm = G170MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G170GatewayHarness(tmp_path=tmp_path, scenario="s4_burst_5", mock_llm=mock_llm, users=users)
    try:
        harness.start()
        # 连续 5 句由 3 个用户轮流提问，第 5 句刚答完立刻 kill -9
        for idx in range(1, 6):
            user = users[(idx - 1) % 3]
            tok = f"TOK_S4_BURST_{user.name.upper()}_{idx}"
            harness.ask_and_wait(user, f"连续第 {idx} 句提问 {tok}", tok)
        harness.kill_9()

        harness.restart_and_verify_all(expect_post_restart_user=users[1])
    finally:
        harness.stop_gracefully()
        mock_llm.close()
