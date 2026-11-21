"""每租户 USD 预算；共享 token 预算的原计费窗口语义。"""

from __future__ import annotations

from collections.abc import Callable

from agent_py_agent.agent.llm_scale.token_budget import _WindowBudget


class UsdBudget(_WindowBudget):
    def __init__(
        self, limit_usd: float, window_seconds: float, *, clock: Callable[[], int] | None = None,
        max_tenants: int = 50_000,
    ) -> None:
        super().__init__(
            float(limit_usd), window_seconds, clock=clock, max_tenants=max_tenants, unlimited=limit_usd <= 0,
        )

    @property
    def unlimited(self) -> bool:
        return self._unlimited

    def try_charge(self, tenant: str, cost_usd: float) -> bool:
        return super().try_charge(tenant, cost_usd)

    def settle(self, tenant: str, estimated_usd: float, actual_usd: float) -> None:
        super().settle(tenant, estimated_usd, actual_usd)
