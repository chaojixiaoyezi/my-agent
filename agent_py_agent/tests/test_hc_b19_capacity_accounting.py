"""K01/K02 离线验收账本及确定性回放。"""

from collections import Counter, defaultdict
from typing import NamedTuple

import pytest


class Event(NamedTuple):
    request_id: str
    kind: str
    at_us: int
    effect_id: str = ""


STAGES = frozenset({"offered", "accepted", "rejected", "started", "delivered", "failed"})
EFFECT_STAGES = frozenset({"effect_started", "effect_closed"})
RESOURCES = frozenset({"native_threads", "fds", "pg_connections", "sqlite_connections", "pipes"})


def fixed_offers(count, rate_per_second, start_us=0):
    if count < 1 or not 1 <= rate_per_second <= 1_000_000 or start_us < 0:
        raise ValueError("count、rate_per_second、start_us 超出有效范围")
    return {
        f"offer-{index + 1}": start_us + index * 1_000_000 // rate_per_second
        for index in range(count)
    }


def account(plan, events, cutoff_us):
    if not plan or cutoff_us < max(plan.values()):
        raise ValueError("cutoff_us 必须覆盖非空投递计划")
    by_id = defaultdict(dict)
    duplicates = Counter()
    unexpected = set()
    active_effects = set()
    effect_stages = defaultdict(set)
    invalid = set()
    later_events = 0
    for request_id, kind, at_us, effect_id in events:
        if at_us > cutoff_us:
            later_events += 1
            continue
        if request_id not in plan:
            unexpected.add(request_id)
        if kind not in STAGES | EFFECT_STAGES or bool(effect_id) != (kind in EFFECT_STAGES):
            raise ValueError(f"request_id={request_id} kind={kind} 或 effect_id 无效")
        identity = (kind, effect_id)
        stages = by_id[request_id]
        if identity in stages:
            duplicates[request_id] += 1
        stages[identity] = min(at_us, stages.get(identity, at_us))
        if kind in EFFECT_STAGES:
            effect_stages[request_id].add(effect_id)

    counts = dict.fromkeys(sorted(STAGES), 0)
    per_request = {}
    for request_id, stages in by_id.items():
        stages_without_effect = {kind: at for (kind, effect), at in stages.items() if not effect}
        offered, accepted, rejected, started, delivered, failed = (
            stages_without_effect.get(kind)
            for kind in ("offered", "accepted", "rejected", "started", "delivered", "failed")
        )
        terminal = delivered if delivered is not None else failed
        rules = (
            (offered, plan.get(request_id, offered)),
            (accepted, offered),
            (rejected, offered),
            (started, accepted),
            (terminal, started),
        )
        if (
            (accepted is not None and rejected is not None)
            or (delivered is not None and failed is not None)
            or any(right is not None and (left is None or right < left) for right, left in rules)
        ):
            invalid.add(request_id)

        for effect_id in effect_stages.get(request_id, ()):
            opened = stages.get(("effect_started", effect_id))
            closed = stages.get(("effect_closed", effect_id))
            if opened is None or started is None or opened < started:
                invalid.add(request_id)
            if closed is not None and (opened is None or closed < opened):
                invalid.add(request_id)
            if opened is None or closed is None or closed < opened or request_id in duplicates:
                active_effects.add((request_id, effect_id))

        if request_id not in plan or request_id in invalid or request_id in duplicates:
            continue
        for kind in stages_without_effect:
            counts[kind] += 1
        per_request[request_id] = {
            "dispatch_lag_us": offered - plan[request_id],
            "queue_age_us": (started if started is not None else cutoff_us) - accepted
            if accepted is not None
            else None,
            "delivery_latency_us": delivered - plan[request_id] if delivered is not None else None,
        }

    missing_offers = sorted(request_id for request_id in plan if ("offered", "") not in by_id.get(request_id, {}))
    return {
        "planned": len(plan),
        "stage_counts": counts,
        "missing_offer_ids": missing_offers,
        "duplicate_events_by_request_id": dict(sorted(duplicates.items())),
        "unexpected_request_ids": sorted(unexpected),
        "invalid_lifecycle_ids": sorted(invalid),
        "unresolved_admission": len(plan) - counts["accepted"] - counts["rejected"],
        "unresolved_delivery": counts["accepted"] - counts["delivered"] - counts["failed"],
        "possible_active_effects": sorted(active_effects),
        "terminal_ids_with_possible_active_effects": sorted({
            request_id for request_id, _ in active_effects
            if ("delivered", "") in by_id[request_id] or ("failed", "") in by_id[request_id]
        }),
        "after_cutoff_events": later_events,
        "per_request": per_request,
    }


def resource_estimates(warm, drains, reserve):
    if set(warm) != RESOURCES or set(reserve) != RESOURCES:
        raise ValueError("warm、reserve 须覆盖全部资源字段")
    if len(drains) != 3 or any(set(sample) != RESOURCES for sample in drains):
        raise ValueError("drains 须提供三次资源齐全的排空观测")
    if any(type(value) is not int or value < 0 for sample in [warm, *drains, reserve] for value in sample.values()):
        raise ValueError("资源观测和预留须为非负整数")
    return {
        kind: {
            "warm": warm[kind],
            "drain_deltas": [sample[kind] - warm[kind] for sample in drains],
            "warm_plus_reserve": warm[kind] + reserve[kind],
            "peak_observed_plus_reserve": max(warm[kind], *(sample[kind] for sample in drains)) + reserve[kind],
        }
        for kind in sorted(RESOURCES)
    }


def test_fixed_offers_include_non_admitted_first_delivery_and_pending_outcomes():
    plan = fixed_offers(6, 3, 10)
    assert list(plan.values()) == [10, 333_343, 666_676, 1_000_010, 1_333_343, 1_666_676]
    events = [
        Event("offer-1", "offered", 10),
        Event("offer-1", "rejected", 12),
        Event("offer-2", "offered", 333_344),
        Event("offer-2", "accepted", 333_345),
        Event("offer-2", "started", 1_300_000),
        Event("offer-2", "delivered", 1_500_000),
        Event("offer-4", "offered", 1_000_010),
        Event("offer-4", "accepted", 1_000_020),
        Event("offer-5", "offered", 1_333_343),
        Event("offer-6", "offered", 1_666_676),
        Event("offer-6", "accepted", 2_000_001),
    ]
    report = account(plan, reversed(events), 2_000_000)
    assert report["planned"] == 6
    assert report["stage_counts"] == {
        "offered": 5, "accepted": 2, "rejected": 1, "started": 1, "delivered": 1, "failed": 0,
    }
    assert report["missing_offer_ids"] == ["offer-3"]
    assert report["unresolved_admission"] == 3
    assert report["unresolved_delivery"] == 1
    assert report["after_cutoff_events"] == 1
    assert report["per_request"]["offer-2"] == {
        "dispatch_lag_us": 1, "queue_age_us": 966_655, "delivery_latency_us": 1_166_657,
    }
    assert report["per_request"]["offer-4"]["queue_age_us"] == 999_980


def test_duplicate_foreign_and_invalid_evidence_cannot_inflate_counts():
    plan = fixed_offers(3, 1_000_000)
    events = [
        Event("offer-1", "offered", 0),
        Event("offer-1", "offered", 0),
        Event("offer-1", "accepted", 3),
        Event("offer-2", "accepted", 3),
        Event("offer-3", "offered", 2),
        Event("offer-3", "started", 3),
        Event("foreign", "offered", 2),
        Event("foreign", "accepted", 3),
    ]
    report = account(plan, events, 4)
    assert report["planned"] == 3
    assert report["duplicate_events_by_request_id"] == {"offer-1": 1}
    assert report["invalid_lifecycle_ids"] == ["offer-2", "offer-3"]
    assert report["unexpected_request_ids"] == ["foreign"]
    assert report["missing_offer_ids"] == ["offer-2"]
    assert report["stage_counts"]["accepted"] == 0
    assert report["unresolved_admission"] == 3


def test_terminal_delivery_can_leave_effects_open_at_cutoff():
    events = [
        Event("offer-1", "offered", 0),
        Event("offer-1", "accepted", 1),
        Event("offer-1", "started", 2),
        Event("offer-1", "effect_started", 3, "provider"),
        Event("offer-1", "effect_started", 3, "cleanup"),
        Event("offer-1", "effect_closed", 4, "provider"),
        Event("offer-1", "delivered", 5),
        Event("offer-1", "effect_closed", 6, "cleanup"),
    ]
    plan = fixed_offers(1, 60)
    report = account(plan, events, 5)
    assert report["stage_counts"]["delivered"] == 1
    assert report["unresolved_delivery"] == 0
    assert report["possible_active_effects"] == [("offer-1", "cleanup")]
    assert report["terminal_ids_with_possible_active_effects"] == ["offer-1"]
    assert account(plan, events, 6)["possible_active_effects"] == []


@pytest.mark.parametrize("rate", [0, 1_000_001])
def test_rejects_unrepresentable_fixed_offer_rate(rate):
    with pytest.raises(ValueError, match="rate_per_second"):
        fixed_offers(1, rate)


def test_resource_estimates_retain_each_drain_and_control_reserve():
    warm = dict.fromkeys(RESOURCES, 8)
    reserve = dict.fromkeys(RESOURCES, 2)
    drains = [warm, warm | {"fds": 9}, warm | {"fds": 7}]
    assert resource_estimates(warm, drains, reserve)["fds"] == {
        "warm": 8, "drain_deltas": [0, 1, -1], "warm_plus_reserve": 10, "peak_observed_plus_reserve": 11,
    }
    with pytest.raises(ValueError, match="三次"):
        resource_estimates(warm, drains[:2], reserve)
