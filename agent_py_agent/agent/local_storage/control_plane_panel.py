
from __future__ import annotations

"""Shared progress panel read model for LocalStore control-plane projections."""

from .control_plane_models import AgentRunRecord, AgentRuntimeQueryContext, SharedProgressPanel

_BLOCKED_STATUSES = frozenset({"BLOCKED"})


class LocalStoreSharedProgressPanelMixin:

    def query_shared_progress_panel(self, context: AgentRuntimeQueryContext) -> SharedProgressPanel:
        runtime = self.query_agent_runtime(context)
        runs = list(runtime.report.runs)
        return SharedProgressPanel(
            context=runtime.context,
            rollup=runtime.report.rollup,
            runs=runs,
            blocked_runs=_blocked_runs(runs),
            inheritance_manifest_refs=_unique_metadata_refs(runs, "inheritance_manifest_ref"),
            failure_handoff_refs=_unique_metadata_refs(runs, "failure_handoff_ref"),
            takeover_readiness_refs=_unique_metadata_refs(runs, "takeover_readiness_ref"),
            warnings=list(runtime.warnings),
        )


def _blocked_runs(runs: list[AgentRunRecord]) -> list[AgentRunRecord]:
    return [run for run in runs if run.status in _BLOCKED_STATUSES]


def _unique_metadata_refs(runs: list[AgentRunRecord], key: str) -> list[str]:
    refs: list[str] = []
    for run in runs:
        ref = str(run.metadata.get(key) or "")
        if ref and ref not in refs:
            refs.append(ref)
    return refs
