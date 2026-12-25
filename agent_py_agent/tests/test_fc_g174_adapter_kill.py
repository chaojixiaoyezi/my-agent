"""G174 飞书适配器进程突然断电演练（真实 Gateway + 真实 Adapter 双子进程 + 7 种 SIGKILL 场景）。

只验证产品行为，不修改产品代码，不缩短产品默认租约时长，不 skip/xfail。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_py_agent.tests.support import g174_adapter_kill as g174_support
from agent_py_agent.tests.support.g174_adapter_kill import (
    G174AdapterKillHarness,
    G174MockLLMServer,
    wait_for_file,
)

# 每条都起真的网关和适配器进程，杀掉再起。
pytestmark = pytest.mark.slow


@pytest.fixture()
def g174_env(tmp_path: Path, request: pytest.FixtureRequest):
    mock_llm = G174MockLLMServer(slow_seconds=3.0)
    mock_llm.start()
    harness = G174AdapterKillHarness(
        tmp_path=tmp_path,
        scenario=request.node.name,
        mock_llm=mock_llm,
    )
    try:
        yield harness
    finally:
        harness.stop_all_gracefully()
        mock_llm.close()


def test_g174_s1_kill_after_put_before_claim(
    g174_env: G174AdapterKillHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景 1：消息刚登记（put_if_absent 之后），还没认领时杀适配器。"""
    orig_template = g174_support._ADAPTER_SITECUSTOMIZE_TEMPLATE
    patched_template = orig_template.replace(
        "def _hook_claim(self, observed, *, owner, now, ttl):",
        "def _hook_claim(self, observed, *, owner, now, ttl, ahead=None):",
    ).replace(
        "return _orig_claim(self, observed, owner=owner, now=now, ttl=ttl)",
        "return _orig_claim(self, observed, owner=owner, now=now, ttl=ttl, ahead=ahead)",
    )
    assert patched_template != orig_template
    monkeypatch.setattr(g174_support, "_ADAPTER_SITECUSTOMIZE_TEMPLATE", patched_template)

    target_tok = "TOK_S1_TARGET"
    hook_ready = g174_env.tmp_path / "s1.ready"
    g174_env.start_gateway()
    g174_env.start_adapter(
        hook_mode="after_put_before_claim",
        hook_marker=target_tok,
        hook_ready_file=hook_ready,
    )

    msg = g174_env.feed_message(f"场景1测试消息 {target_tok}", target_tok)
    g174_env.wait_dispatched(msg)
    wait_for_file(hook_ready, timeout=90.0)

    g174_env.kill_9_adapter()
    restart_started = time.monotonic()
    g174_env.start_adapter()

    g174_env.verify_recovery_and_all_assertions(restart_started=restart_started)


def test_g174_s2_kill_after_claim_before_submit(g174_env: G174AdapterKillHarness) -> None:
    """场景 2：认领之后、还没交给网关时杀适配器。"""
    target_tok = "TOK_S2_TARGET"
    hook_ready = g174_env.tmp_path / "s2.ready"
    g174_env.start_gateway()
    g174_env.start_adapter(
        hook_mode="after_claim_before_submit",
        hook_marker=target_tok,
        hook_ready_file=hook_ready,
    )

    msg = g174_env.feed_message(f"场景2测试消息 {target_tok}", target_tok)
    g174_env.wait_dispatched(msg)
    wait_for_file(hook_ready, timeout=90.0)

    g174_env.kill_9_adapter()
    restart_started = time.monotonic()
    g174_env.start_adapter()

    g174_env.verify_recovery_and_all_assertions(restart_started=restart_started)


def test_g174_s3_kill_after_submit_before_record(g174_env: G174AdapterKillHarness) -> None:
    """场景 3：已经交给网关、网关已受理，适配器还没记下来时杀适配器。"""
    target_tok = "TOK_S3_TARGET"
    hook_ready = g174_env.tmp_path / "s3.ready"
    g174_env.start_gateway()
    g174_env.start_adapter(
        hook_mode="after_submit_before_record",
        hook_marker=target_tok,
        hook_ready_file=hook_ready,
    )

    msg = g174_env.feed_message(f"场景3测试消息 {target_tok}", target_tok)
    g174_env.wait_dispatched(msg)
    wait_for_file(hook_ready, timeout=90.0)

    g174_env.kill_9_adapter()
    restart_started = time.monotonic()
    g174_env.start_adapter()

    g174_env.verify_recovery_and_all_assertions(restart_started=restart_started)


def test_g174_s4_kill_after_gateway_done_before_send(g174_env: G174AdapterKillHarness) -> None:
    """场景 4：网关已经答完，适配器还没发回复时杀适配器。"""
    target_tok = "TOK_S4_TARGET"
    hook_ready = g174_env.tmp_path / "s4.ready"
    g174_env.start_gateway()
    g174_env.start_adapter(
        hook_mode="after_gateway_done_before_send",
        hook_marker=target_tok,
        hook_ready_file=hook_ready,
    )

    msg = g174_env.feed_message(f"场景4测试消息 {target_tok}", target_tok)
    g174_env.wait_dispatched(msg)
    wait_for_file(hook_ready, timeout=90.0)

    g174_env.kill_9_adapter()
    restart_started = time.monotonic()
    g174_env.start_adapter()

    g174_env.verify_recovery_and_all_assertions(restart_started=restart_started)


def test_g174_s5_kill_after_send_before_mark_sent(g174_env: G174AdapterKillHarness) -> None:
    """场景 5：回复已经发出去，适配器还没记下“发完了”时杀适配器。"""
    target_tok = "TOK_S5_TARGET"
    hook_ready = g174_env.tmp_path / "s5.ready"
    g174_env.start_gateway()
    g174_env.start_adapter(
        hook_mode="after_send_before_mark_sent",
        hook_marker=target_tok,
        hook_ready_file=hook_ready,
    )

    msg = g174_env.feed_message(f"场景5测试消息 {target_tok}", target_tok)
    g174_env.wait_dispatched(msg)
    wait_for_file(hook_ready, timeout=90.0)

    g174_env.kill_9_adapter()
    restart_started = time.monotonic()
    g174_env.start_adapter()

    g174_env.verify_recovery_and_all_assertions(
        restart_started=restart_started,
        allow_same_dedupe_replay_ids={msg.message_id},
    )


def test_g174_s6_kill_burst_5_on_3rd(g174_env: G174AdapterKillHarness) -> None:
    """场景 6：同一个人连发 5 条，第 3 条处理到一半时杀适配器。"""
    target_tok = "TOK_S6_M3"
    hook_ready = g174_env.tmp_path / "s6.ready"
    g174_env.start_gateway()
    g174_env.start_adapter(
        hook_mode="after_submit_before_record",
        hook_marker=target_tok,
        hook_ready_file=hook_ready,
    )

    msgs = [
        g174_env.feed_message(f"连发第 {idx} 条 TOK_S6_M{idx}", f"TOK_S6_M{idx}")
        for idx in range(1, 6)
    ]
    for msg in msgs:
        g174_env.wait_dispatched(msg)
    wait_for_file(hook_ready, timeout=90.0)

    g174_env.kill_9_adapter()
    restart_started = time.monotonic()
    g174_env.start_adapter()

    # 前一条还在答时到的消息会并进那一轮一起答，不单独回一条。
    g174_env.verify_recovery_and_all_assertions(restart_started=restart_started, may_join_a_turn=True)


def test_g174_s7_kill_adapter_and_gateway_together(g174_env: G174AdapterKillHarness) -> None:
    """场景 7：适配器和网关同时被杀。"""
    target_tok = "TOK_S7_BOTH"
    g174_env.start_gateway()
    g174_env.start_adapter()

    msg = g174_env.feed_message(f"双杀慢速任务 SLOW_3S {target_tok}", target_tok)
    g174_env.wait_dispatched(msg)
    g174_env.mock_llm.wait_for_prompt_entered(target_tok, timeout=90.0)

    g174_env.kill_9_both()
    restart_started = time.monotonic()
    g174_env.start_gateway()
    g174_env.start_adapter()

    g174_env.verify_recovery_and_all_assertions(
        restart_started=restart_started,
        require_exact_reply_token=False,
    )
