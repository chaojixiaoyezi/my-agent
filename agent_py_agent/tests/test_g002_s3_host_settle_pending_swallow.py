"""任务 002 子代理 3 红测试（提交 5ed76b143 P1）：
host_delivery_settlement.py:319 标 # keep:，但 phase == 'pending' 发生 PermissionError 或 SQLite 非忙损坏错误时，
既不置 unreadable 也不置 retry_soon，没有任何计数或原因码，扫描直接切入 sent 并谎报 count_complete=True / last_complete_sweep。
"""
from __future__ import annotations

import time

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter import host_delivery_settlement as settlement
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore
from agent_py_agent.tests.test_fr_dl_pending_settle import example


def test_pending_phase_permission_error_is_swallowed_and_falsely_certifies_complete_sweep(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    now = time.time()
    row = example("unreadable-pending", now, age=1, phase="recipient_rejected", code=99992351)
    try:
        assert store.put_if_absent(row)[1]
        pending_file = store._pending_path(row.stable_id)
        assert pending_file.is_file()
        pending_file.chmod(0o000)
        try:
            cursor = {}
            for _ in range(6):
                step = settlement.advance_page(delivery._HostSettlementIO, store.root, cursor, now)
                cursor = step["cursor"]
                if step["complete"]:
                    break
        finally:
            pending_file.chmod(0o600)
        summary = settlement._summary(cursor)
        # 待结算原件因 PermissionError 未能结算仍留在 pending/，不应静默认证为完整清扫完成且休眠 24 小时
        assert pending_file.exists() and not store.was_sent(row.stable_id)
        assert cursor.get("count_complete") is False or summary["state"] != "last_complete_sweep", (
            f"pending 阶段 PermissionError 被静默吞掉并谎报完整盘点: cursor={cursor}, summary={summary}"
        )
    finally:
        store.close()
