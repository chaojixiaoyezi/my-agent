
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RunnerJobLimitResult:
    allowed_jobs: list[Any]
    blocked_count: int
    reason: str
    role_counts: dict[str, int] = field(default_factory=dict)
    role_blocked_jobs: list[Any] = field(default_factory=list)
    deferred_jobs: list[Any] = field(default_factory=list)


def limit_runner_jobs(
    jobs: list[Any],
    *,
    runner_start_rate: int = 0,
    active_count: int = 0,
    role_limits: dict[str, int] | None = None,
) -> RunnerJobLimitResult:
    eligible, role_blocked = _apply_role_limits(jobs, role_limits or {})
    capacity = len(eligible)
    if runner_start_rate > 0:
        capacity = max(0, runner_start_rate - max(0, active_count))
    allowed, deferred = eligible[:capacity], eligible[capacity:]
    return RunnerJobLimitResult(
        allowed_jobs=allowed,
        blocked_count=len(role_blocked) + len(deferred),
        reason=_limit_reason(bool(deferred), bool(role_blocked)),
        role_counts=_role_counts(allowed),
        role_blocked_jobs=role_blocked,
        deferred_jobs=deferred,
    )


def _limit_reason(start_rate_limited: bool, role_limited: bool) -> str:
    if start_rate_limited and role_limited:
        return "limited_by_start_rate_and_role_budget"
    if start_rate_limited:
        return "limited_by_start_rate"
    if role_limited:
        return "limited_by_role_budget"
    return "not_limited"


def _apply_role_limits(jobs: list[Any], role_limits: dict[str, int]) -> tuple[list[Any], list[Any]]:
    if not role_limits:
        return jobs, []
    allowed: list[Any] = []
    blocked: list[Any] = []
    counts: dict[str, int] = {}
    normalized_limits = {str(role): max(0, int(limit)) for role, limit in role_limits.items()}
    for job in jobs:
        role = _job_role(job)
        current = counts.get(role, 0)
        limit = normalized_limits.get(role)
        if limit is not None and current >= limit:
            blocked.append(job)
        else:
            allowed.append(job)
            counts[role] = current + 1
    return allowed, blocked


def _role_counts(jobs: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in jobs:
        role = _job_role(job)
        counts[role] = counts.get(role, 0) + 1
    return counts


def _job_role(job: Any) -> str:
    task = job[1] if isinstance(job, tuple) and len(job) > 1 else None
    return str(getattr(task, "role", "") or "general")
