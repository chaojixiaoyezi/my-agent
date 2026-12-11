#!/usr/bin/env python3
"""Check that every model-facing tool JSON schema stays within the token budget."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MAX_TOOL_SCHEMA_TOKENS = 2000
# 本次只对一等公民（固定脚本、监控、技能）强制上限；其他工具只打印大小，下个版本再瘦身。
FIRST_CLASS_TOOLS = frozenset({
    "scripts", "schedule", "skill_search", "skill_feedback", "skill_summarize", "skill_transfer",
})


@dataclass(frozen=True)
class ToolSchemaMeasurement:
    """One measured model-facing tool schema entry."""

    name: str
    tokens: int
    chars: int


def measure_tool_spec(spec: dict[str, Any]) -> tuple[int, int]:
    """Measure compact JSON token count and character length for one tool spec."""

    from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

    compact_json = json.dumps(spec, ensure_ascii=False, separators=(",", ":"))
    return estimate_tokens(compact_json), len(compact_json)


@contextlib.contextmanager
def _isolated_env(root: Path):
    home_dir = root / "home"
    tmp_dir = root / "tmp"
    home_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    my_agent_home = home_dir / ".my-agent"
    keys = ("HOME", "MY_AGENT_HOME", "TMPDIR")
    previous = {key: os.environ.get(key) for key in keys}
    os.environ["HOME"] = str(home_dir)
    os.environ["MY_AGENT_HOME"] = str(my_agent_home)
    os.environ["TMPDIR"] = str(tmp_dir)
    try:
        yield my_agent_home, root / "ws"
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def build_model_tool_specs() -> list[dict[str, Any]]:
    """Build every model-facing tool spec (including deferred tools) in an isolated home."""

    from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_anthropic_tool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    # 显式把临时目录建在 /private/tmp（若当前 TMPDIR 不在系统只读区则沿用其目录）并隔离 HOME/MY_AGENT_HOME。
    with tempfile.TemporaryDirectory(prefix="tool-schema-budget-") as tmp_root:
        with _isolated_env(Path(tmp_root)) as (my_agent_home, workspace):
            workspace.mkdir(parents=True, exist_ok=True)
            agent = SimpleAgent(
                AgentConfig(
                    model_backend="echo",
                    my_agent_home=str(my_agent_home),
                    enable_plugins=False,
                    enable_tools=True,
                ),
                workspace,
            )
            specs = list(agent.tools.specs(include_orchestration=True))
            return [tool_model_spec_to_anthropic_tool(spec) for spec in specs]


def evaluate_tool_schema_budget(
    specs: Iterable[dict[str, Any]],
    *,
    max_tokens: int = MAX_TOOL_SCHEMA_TOKENS,
    enforced: frozenset[str] | None = None,
) -> tuple[list[ToolSchemaMeasurement], list[ToolSchemaMeasurement]]:
    """Measure all specs and return (sorted_rows, offenders); enforced=None gates every tool."""

    rows: list[ToolSchemaMeasurement] = []
    for spec in specs:
        tokens, chars = measure_tool_spec(spec)
        rows.append(
            ToolSchemaMeasurement(
                name=str(spec.get("name") or "<unnamed>"),
                tokens=tokens,
                chars=chars,
            )
        )
    rows.sort(key=lambda row: (-row.tokens, -row.chars, row.name))
    offenders = [
        row for row in rows
        if row.tokens > max_tokens and (enforced is None or row.name in enforced)
    ]
    return rows, offenders


def format_budget_report(
    rows: list[ToolSchemaMeasurement],
    offenders: list[ToolSchemaMeasurement],
    *,
    max_tokens: int = MAX_TOOL_SCHEMA_TOKENS,
) -> str:
    """Format a size-sorted table and offender summary."""

    name_width = max([len("TOOL"), *(len(row.name) for row in rows)])
    lines = [
        f"Tool schema budget check (limit: {max_tokens} tokens, total: {len(rows)} tools)",
        f"{'TOOL':<{name_width}}  {'TOKENS':>8}  {'CHARS':>8}  STATUS",
        f"{'-' * name_width}  {'-' * 8}  {'-' * 8}  ------",
    ]
    gated = {row.name for row in offenders}
    for row in rows:
        status = "OK" if row.tokens <= max_tokens else ("OVER" if row.name in gated else "over (not gated)")
        lines.append(f"{row.name:<{name_width}}  {row.tokens:>8}  {row.chars:>8}  {status}")
    if offenders:
        lines.append("")
        lines.append(f"FAIL: {len(offenders)} tool(s) exceed {max_tokens} tokens:")
        for row in offenders:
            lines.append(f"  - {row.name}: {row.tokens} tokens ({row.chars} chars)")
    else:
        lines.append("")
        lines.append(f"PASS: every gated tool is within {max_tokens} tokens.")
    return "\n".join(lines)


def check_tool_schema_budget(
    specs: Iterable[dict[str, Any]] | None = None,
    *,
    max_tokens: int = MAX_TOOL_SCHEMA_TOKENS,
    stream: TextIO | None = None,
    enforced: frozenset[str] | None = None,
) -> int:
    """Measure tool specs, print the sorted report, and return 1 if a gated tool exceeds max_tokens."""

    target_specs = build_model_tool_specs() if specs is None else list(specs)
    rows, offenders = evaluate_tool_schema_budget(target_specs, max_tokens=max_tokens, enforced=enforced)
    output = format_budget_report(rows, offenders, max_tokens=max_tokens)
    print(output, file=stream or sys.stdout)
    return 1 if offenders else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce per-tool JSON schema token budget.")
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=MAX_TOOL_SCHEMA_TOKENS,
        help=f"Maximum allowed tokens per tool compact JSON spec (default: {MAX_TOOL_SCHEMA_TOKENS}).",
    )
    args = parser.parse_args(argv)
    return check_tool_schema_budget(max_tokens=args.max_tokens, enforced=FIRST_CLASS_TOOLS)


if __name__ == "__main__":
    raise SystemExit(main())
