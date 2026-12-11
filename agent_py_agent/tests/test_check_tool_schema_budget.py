"""Unit test for scripts/check_tool_schema_budget.py using synthetic specs."""

from __future__ import annotations

import io

from scripts.check_tool_schema_budget import (
    MAX_TOOL_SCHEMA_TOKENS,
    check_tool_schema_budget,
)


def _synthetic_spec(name: str, description: str, param_count: int = 1) -> dict[str, object]:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": {
                f"arg_{index}": {"type": "string", "description": description}
                for index in range(param_count)
            },
            "additionalProperties": False,
        },
    }


def test_check_tool_schema_budget_reports_sorted_table_and_offenders():
    small_spec = _synthetic_spec("small_tool", "Read one value.", param_count=1)
    medium_spec = _synthetic_spec("medium_tool", "Read several values with extra notes.", param_count=3)
    oversized_spec = _synthetic_spec("oversized_tool", "x " * 1800, param_count=4)

    under_buf = io.StringIO()
    under_rc = check_tool_schema_budget(
        [small_spec, medium_spec],
        max_tokens=MAX_TOOL_SCHEMA_TOKENS,
        stream=under_buf,
    )
    under_out = under_buf.getvalue()
    assert under_rc == 0
    assert "PASS:" in under_out
    assert under_out.index("medium_tool") < under_out.index("small_tool")

    over_buf = io.StringIO()
    over_rc = check_tool_schema_budget(
        [small_spec, oversized_spec, medium_spec],
        max_tokens=MAX_TOOL_SCHEMA_TOKENS,
        stream=over_buf,
    )
    over_out = over_buf.getvalue()
    assert over_rc == 1
    assert "FAIL:" in over_out
    assert "oversized_tool" in over_out
    assert "OVER" in over_out
    assert over_out.index("oversized_tool") < over_out.index("medium_tool") < over_out.index("small_tool")

    scoped_buf = io.StringIO()
    scoped_rc = check_tool_schema_budget(
        [small_spec, oversized_spec],
        max_tokens=MAX_TOOL_SCHEMA_TOKENS,
        stream=scoped_buf,
        enforced=frozenset({"small_tool"}),
    )
    assert scoped_rc == 0
    assert "oversized_tool" in scoped_buf.getvalue() and "over (not gated)" in scoped_buf.getvalue()
