"""S5-8（D-9）：竞争感知的 owner 公平份额判定（停泊长轮询与原生流池共用）的边界语义。"""
from __future__ import annotations

from agent_py_agent.agent.common.owner_fair_share import (
    OWNER_STARVED_HOLD_SECONDS,
    ContentionFairShare,
)


def test_borrowing_is_unchanged_without_contention():
    fair = ContentionFairShare(8)
    for count in range(8):
        assert fair.admit("A", count, count, 1, 0.0)
    # 已达保障份额的 owner 池满被拒不算饥饿，不会因此压住别的 owner 借用。
    fair.note_full("A", 6, 2, 0.0)
    assert fair.admit("C", 4, 7, 2, 0.0)


def test_over_share_owner_is_refused_only_while_free_slots_do_not_exceed_starved_owners():
    fair = ContentionFairShare(8)
    fair.note_full("D", 0, 2, 0.0)
    assert fair.guaranteed(2) == 2
    assert not fair.admit("A", 6, 7, 2, 0.0)
    assert not fair.admit("B", 2, 7, 2, 0.0)
    # 低于保障份额的 owner 不受竞争门限制；空闲名额多于饥饿 owner 数时重 owner 照常借用。
    assert fair.admit("B", 1, 7, 2, 0.0)
    assert fair.admit("A", 6, 6, 2, 0.0)
    # 饥饿 owner 自己放行后移出饥饿表，竞争随即结束。
    assert fair.admit("D", 0, 7, 2, 0.0)
    assert fair.admit("A", 6, 7, 3, 0.0)


def test_starved_record_expires_after_hold_seconds():
    fair = ContentionFairShare(8)
    fair.note_full("D", 0, 2, 100.0)
    assert not fair.admit("A", 6, 7, 2, 100.0 + OWNER_STARVED_HOLD_SECONDS - 0.001)
    assert fair.admit("A", 6, 7, 2, 100.0 + OWNER_STARVED_HOLD_SECONDS)


def test_guaranteed_share_floor_admits_a_new_owner_even_when_starved_owners_outnumber_free_slots():
    fair = ContentionFairShare(4)
    fair.note_full("X", 0, 4, 0.0)
    fair.note_full("Y", 0, 4, 0.0)
    assert fair.guaranteed(4) == 1
    assert fair.admit("N", 0, 3, 4, 0.0)


def test_starved_table_is_bounded_by_capacity():
    fair = ContentionFairShare(2)
    for index in range(5):
        fair.note_full(f"S{index}", 0, 0, float(index))
    assert list(fair._starved) == ["S3", "S4"]
