"""静态检验存储页预算来源与边界；不启动维护任务，也不创建或删除业务文件。"""
from __future__ import annotations

import ast
from pathlib import Path

from scripts.build_constants_catalog import _module_entries

_ROOT = Path(__file__).resolve().parents[2]
_AGENT = _ROOT / "agent_py_agent" / "agent"
_POINTERS = _AGENT / "conversation" / "compact_legacy_pointers.py"
_BUDGET = _AGENT / "contracts" / "storage_lane_budget.py"
_DEFAULTS = _AGENT / "settings" / "defaults.py"


def test_compact_pointer_page_consumes_shared_entry_and_byte_budgets():
    tree = ast.parse(_POINTERS.read_text(encoding="utf-8"))
    page = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_page")
    cap, = (node for node in ast.walk(page) if isinstance(node, ast.Call)
            and ast.unparse(node.func) == "req.budget.capped")
    imported = {alias.asname or alias.name: alias.name
                for stmt in tree.body if isinstance(stmt, ast.ImportFrom)
                and stmt.module == "contracts.storage_lane_budget" and stmt.level == 2
                for alias in stmt.names}
    limits = {kw.arg: ast.unparse(kw.value) for kw in cap.keywords}
    assert (imported.get(limits["items"]), imported.get(limits["size"])) == (
        "STORAGE_LANE_SLICE_ENTRIES", "STORAGE_LANE_SLICE_BYTES",
    )
    # 25 毫秒是本通道留给下一项的本地边界，不是通用墙钟额度。
    assert limits["ms"] == "_COMPACT_POINTER_PAGE_MS"


def test_shared_page_defaults_preserve_effective_limits_and_local_boundaries():
    tree = ast.parse(_BUDGET.read_text(encoding="utf-8"))
    sources = {t.id: node.value.id for node in tree.body if isinstance(node, ast.Assign)
               and isinstance(node.value, ast.Name) for t in node.targets if isinstance(t, ast.Name)}
    caps = {e["name"]: e["value"] for e in _module_entries(_ROOT, _DEFAULTS)}
    assert caps[sources["STORAGE_LANE_SLICE_ENTRIES"]] == 128
    assert caps[sources["STORAGE_LANE_SLICE_BYTES"]] == 8 * 1024 * 1024
    local = {e["name"]: e["value"] for e in _module_entries(_ROOT, _POINTERS)}
    assert local["_COMPACT_POINTER_PAGE_MS"] == 25
    assert local["_COMPACT_POINTER_MAX_FILE_BYTES"] == 64 * 1024
