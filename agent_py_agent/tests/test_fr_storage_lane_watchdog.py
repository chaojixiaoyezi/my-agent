"""Test-only driver for a fixed cohort; its progress counters are not permission to retire any file."""
from __future__ import annotations

from dataclasses import dataclass, replace

import pytest


@dataclass(frozen=True)
class StorageVisit:
    indexed: int = 0
    published: bool = False
    after: int = 0
    entries: int = 0
    cursor_done: bool = False
    idle: bool = False
    body_exists: bool = True
    sidecar_exists: bool = True


def drive_retirement(rows, visit, *, max_stalled=100):
    """Watch committed milestones, not repeated wakeups; keep a separate finite total allowance."""
    high = (0, False, 0)
    stalled = 0
    maximum = max_stalled + 3 * rows
    for tick in range(maximum):
        seen = visit(tick)
        assert 0 <= seen.indexed <= rows and 0 <= seen.after <= rows and 0 <= seen.entries <= rows, seen
        if (seen.published and seen.after == seen.entries == rows and seen.cursor_done and seen.idle
                and not seen.body_exists and not seen.sidecar_exists):
            return
        current = max(high[0], seen.indexed), high[1] or seen.published, max(high[2], seen.after)
        stalled = stalled + 1 if high == current else 0
        high = current
        if stalled == max_stalled:
            raise AssertionError(f"no committed progress for {stalled} visits at {tick + 1}: {seen!r}")
    raise AssertionError(f"total test allowance {maximum} reached: {seen!r}")


def test_slow_advancing_cohort_finishes_after_the_old_total_limit():
    rows = 258
    visits = []

    def visit(tick):
        visits.append(tick)
        indexed = min(rows, 8 * (tick + 1))
        after = min(rows, max(0, tick - 32) // 2)
        done = after == rows
        return StorageVisit(indexed, indexed == rows, after, after, done, done, not done, not done)

    drive_retirement(rows, visit)
    assert len(visits) > 100


@pytest.mark.parametrize("missing", [{"published": False}, {"after": 7}, {"entries": 7}, {"cursor_done": False},
                                     {"idle": False}, {"body_exists": True}, {"sidecar_exists": True}])
def test_cosmetic_activity_does_not_finish_or_replenish_an_incomplete_cohort(missing):
    incomplete = replace(StorageVisit(8, True, 8, 8, True, True, False, False), **missing)
    # Alternating an already observed index position cannot buy another window.
    with pytest.raises(AssertionError, match="no committed progress for 5 visits"):
        drive_retirement(8, lambda tick: replace(incomplete, indexed=8 - tick % 2), max_stalled=5)


def test_slow_but_unfinished_work_still_has_an_absolute_bound():
    with pytest.raises(AssertionError, match="total test allowance 29 reached"):
        drive_retirement(8, lambda tick: StorageVisit(indexed=tick // 4), max_stalled=5)
