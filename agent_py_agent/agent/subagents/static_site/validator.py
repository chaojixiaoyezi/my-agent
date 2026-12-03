"""把静态站点检查事实写成现有的子代理验收回执。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...contracts.static_site_check import check_static_site
from ..execution.executor_helpers import _test_name, _utc_now_iso
from ..execution.records import TestExecutionRecord


def run_static_site_check(test: dict[str, Any], workspace_root: Path) -> TestExecutionRecord:
    outcome = check_static_site(test, workspace_root)
    return TestExecutionRecord(
        test_name=_test_name(test),
        executed=outcome.executed,
        exit_code=0 if outcome.passed else 1,
        executed_at=_utc_now_iso(),
        error=outcome.error,
        validation_method="static_site_check",
        validation_result=outcome.result.to_dict(),
    )
