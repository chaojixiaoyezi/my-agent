#!/usr/bin/env python3

from __future__ import annotations

"""Enforce one-way runtime imports and keep developer harnesses off the hot path."""

import argparse
import ast
import importlib.util
import json
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from package_boundary_policy import is_dev_only_module

BASELINE_REL = "agent_py_agent/tests/fixtures/import_boundary_baseline.json"
BASELINE_SCHEMA = "import_boundary_baseline.v1"

PACKAGE_RANKS = {
    package: rank
    for rank, packages in enumerate((
        ("common", "io", "concurrency", "observability"),
        ("contracts", "settings", "runtime_db", "local_storage", "session_lock"),
        ("user_space", "memory_store", "memory_routing", "memory_archive", "conversation",
         "tooling", "capability", "scheduler", "workflows", "assets", "ingestion",
         "plugin_host", "plugin_channel", "plugin_display", "plugin_events", "plugin_permissions"),
        ("agent_core", "subagents", "gateway_parts", "business_spaces"),
    ))
    for package in packages
}


@dataclass(frozen=True)
class LayerRule:
    source_prefix: str
    forbidden_prefixes: tuple[str, ...]


LAYER_RULES = (
    LayerRule("agent_py_agent.cli", ("agent_py_agent.agent.memory_store", "agent_py_agent.agent.tooling", "agent_py_agent.agent.subagents")),
    LayerRule("agent_py_agent.agent.agent_core", ("agent_py_agent.cli", "agent_py_agent.agent.adapter")),
    LayerRule("agent_py_agent.agent.subagents", ("agent_py_agent.cli", "agent_py_agent.agent.agent_core", "agent_py_agent.agent.gateway_parts")),
    LayerRule("agent_py_agent.agent.gateway_parts", ("agent_py_agent.cli", "agent_py_agent.agent.agent_core", "agent_py_agent.agent.subagents")),
    LayerRule("agent_py_agent.agent.memory_store", ("agent_py_agent.agent.memory_routing", "agent_py_agent.agent.memory_archive")),
    LayerRule("agent_py_agent.agent.memory_routing", ("agent_py_agent.agent.subagents", "agent_py_agent.agent.agent_core")),
    LayerRule("agent_py_agent.agent.memory_archive", ("agent_py_agent.agent.subagents", "agent_py_agent.agent.agent_core")),
    LayerRule("agent_py_agent.agent.tooling", ("agent_py_agent.agent.agent_core", "agent_py_agent.agent.subagents")),
    LayerRule("agent_py_agent.agent.adapter", ("agent_py_agent.agent.agent_core", "agent_py_agent.agent.subagents")),
    LayerRule("agent_py_agent.agent.extensions", ("agent_py_agent.agent.agent_core", "agent_py_agent.agent.subagents")),
)

# Exact historical debts from the pre-P1 codebase. The boundary is enforced as
# "no new debt": changing either endpoint stops matching and fails CI. Removal
# only shrinks this list; broad wildcard exemptions are intentionally forbidden.
LEGACY_LAYER_EXCEPTIONS = frozenset(
    {
        ("agent_py_agent.cli._actions", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.cli._actions", "agent_py_agent.agent.subagents.services.actions"),
        ("agent_py_agent.cli._board", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.cli._hierarchy", "agent_py_agent.agent.subagents.services.hierarchy.recovery"),
        ("agent_py_agent.cli._hierarchy", "agent_py_agent.agent.subagents.services.hierarchy.scheduler"),
        ("agent_py_agent.cli._inspection", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.cli._inspection", "agent_py_agent.agent.subagents.run_budget"),
        ("agent_py_agent.cli._leadership", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.cli._review_tests", "agent_py_agent.agent.subagents.execution.executor"),
        ("agent_py_agent.cli._review_tests", "agent_py_agent.agent.subagents.execution.report"),
        ("agent_py_agent.cli._review_tests", "agent_py_agent.agent.subagents.execution.test_items"),
        ("agent_py_agent.cli._review_tests", "agent_py_agent.agent.subagents.test_failure_classification"),
        ("agent_py_agent.cli.dispatch_background", "agent_py_agent.agent.subagents.process_control"),
        ("agent_py_agent.cli.local_commands", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.cli.task_commands", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.agent.tooling.controlled_exec", "agent_py_agent.agent.subagents.controlled_exec_gateway"),
        ("agent_py_agent.agent.tooling.controlled_exec", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.agent.tooling.controlled_exec", "agent_py_agent.agent.subagents.shell_gateway"),
        ("agent_py_agent.agent.tooling.controlled_exec", "agent_py_agent.agent.subagents.shell_gateway_execution"),
        ("agent_py_agent.agent.tooling.controlled_exec", "agent_py_agent.agent.subagents.task_trash"),
        ("agent_py_agent.agent.tooling.web_project_integrity", "agent_py_agent.agent.subagents.static_site"),
        ("agent_py_agent.agent.gateway_parts.request_execution", "agent_py_agent.agent.agent_core.runtime_mixin"),
        ("agent_py_agent.agent.memory_archive.compact_runtime_handoff", "agent_py_agent.agent.subagents.models"),
        ("agent_py_agent.agent.memory_archive.compact_work_state.sources", "agent_py_agent.agent.subagents.services.agent_run_state"),
        ("agent_py_agent.agent.memory_archive.compact_work_state.run_intent_sources", "agent_py_agent.agent.subagents.services.agent_run_state"),
        ("agent_py_agent.agent.subagents.services.workflow", "agent_py_agent.agent.agent_core.orchestration.tool_grants"),
    }
)


@dataclass(frozen=True)
class ImportBoundaryFinding:
    code: str
    source: str
    target: str
    line: int


@dataclass(frozen=True)
class ImportEdge:
    target: str
    line: int
    deferred: bool


@dataclass(frozen=True)
class ImportBaseline:
    eager_components: tuple[frozenset[str], ...] = ()
    full_components: tuple[frozenset[str], ...] = ()
    cycle_closing_deferred: frozenset[tuple[str, str]] = frozenset()
    rank_violations: frozenset[tuple[str, str]] = frozenset()

    def payload(self) -> dict:
        return {
            "schema": BASELINE_SCHEMA,
            "eager_components": sorted(sorted(component) for component in self.eager_components),
            "full_components": sorted(sorted(component) for component in self.full_components),
            "cycle_closing_deferred": sorted(self.cycle_closing_deferred),
            "rank_violations": sorted(self.rank_violations),
        }


def _load_baseline(root: Path) -> ImportBaseline:
    try:
        payload = json.loads((root / BASELINE_REL).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ImportBaseline()
    if not isinstance(payload, dict) or payload.get("schema") != BASELINE_SCHEMA:
        raise ValueError(f"{BASELINE_REL}: schema must be {BASELINE_SCHEMA}")

    def rows(key: str) -> list[list[str]]:
        value = payload.get(key)
        if not isinstance(value, list) or any(
            not isinstance(row, list) or not row or any(not isinstance(item, str) or not item for item in row)
            for row in value
        ):
            raise ValueError(f"{BASELINE_REL}: {key} must contain non-empty lists of module names")
        return value

    def pairs(key: str) -> frozenset[tuple[str, str]]:
        edges = rows(key)
        if any(len(edge) != 2 for edge in edges):
            raise ValueError(f"{BASELINE_REL}: {key} must contain source/target pairs")
        return frozenset((source, target) for source, target in edges)

    return ImportBaseline(
        tuple(frozenset(row) for row in rows("eager_components")),
        tuple(frozenset(row) for row in rows("full_components")),
        pairs("cycle_closing_deferred"),
        pairs("rank_violations"),
    )


def check_import_boundaries(root: Path = ROOT) -> list[ImportBoundaryFinding]:
    imports = _production_imports(root)
    baseline = _load_baseline(root)
    return _boundary_findings(imports, _graph_snapshot(imports), baseline)


def _production_python_files(root: Path) -> list[Path]:
    package_root = root / "agent_py_agent"
    paths = list(package_root.glob("*.py"))
    for source_root in (package_root / "agent", package_root / "cli"):
        paths.extend(source_root.rglob("*.py"))
    return sorted(paths)


def _module_name(root: Path, path: Path) -> str:
    return ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")


def _module_index(root: Path, paths: list[Path]) -> set[str]:
    # 包及其子模块来自源码路径，无需导入被检查的代码。
    package_root = root / "agent_py_agent"
    modules: set[str] = set()
    for path in paths:
        module = _module_name(root, path)
        while module and module not in modules:
            modules.add(module)
            module = module.rpartition(".")[0]
    if (package_root / "tests").is_dir():
        modules.add("agent_py_agent.tests")
    return modules


def _production_imports(root: Path) -> dict[str, tuple[str, list[ImportEdge]]]:
    paths = _production_python_files(root)
    modules = _module_index(root, paths)
    imports = {}
    for path in paths:
        source = _module_name(root, path)
        if not is_dev_only_module(source):
            imports[source] = (path.relative_to(root).as_posix(), _imports_for(path, source, modules))
    return imports


def _import_bindings(node: ast.Import | ast.ImportFrom) -> list[tuple[str, str]]:
    if isinstance(node, ast.Import):
        return [(alias.asname or alias.name.partition(".")[0],
                 "module" if alias.name in {"typing", "typing_extensions"} else "") for alias in node.names]
    from_typing = node.level == 0 and node.module in {"typing", "typing_extensions"}
    return [(alias.asname or alias.name, "flag" if from_typing and alias.name == "TYPE_CHECKING" else "")
            for alias in node.names]


def _typing_aliases(body: list[ast.stmt], inherited: dict[str, str] | None = None) -> dict[str, str]:
    aliases = dict(inherited or {})
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            aliases.update((name, kind) for name, kind in _import_bindings(node) if kind)

    # 只在可证明该名字仍是 typing 标记时排除分支。重绑定时保守保留运行依赖。
    stack: list[ast.AST] = list(body)
    while aliases and stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name, kind in _import_bindings(node):
                if name == "*":
                    aliases.clear()
                elif name in aliases and aliases[name] != kind:
                    del aliases[name]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            aliases.pop(node.name, None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            aliases.pop(node.id, None)
        else:
            if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
                aliases.pop(node.name, None)
            elif isinstance(node, ast.MatchMapping):
                aliases.pop(node.rest, None)
            stack.extend(ast.iter_child_nodes(node))
    return aliases


def _runtime_condition(test: ast.expr, aliases: dict[str, str]) -> bool | None:
    if isinstance(test, ast.Name) and aliases.get(test.id) == "flag":
        return False
    if (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            and isinstance(test.value, ast.Name) and aliases.get(test.value.id) == "module"):
        return False
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        value = _runtime_condition(test.operand, aliases)
        return None if value is None else not value
    if isinstance(test, ast.BoolOp):
        decisive = isinstance(test.op, ast.Or)
        values = [_runtime_condition(value, aliases) for value in test.values]
        if decisive in values:
            return decisive
        if None not in values:
            return not decisive
    return None


def _imports_for(path: Path, source_module: str, modules: set[str]) -> list[ImportEdge]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    source_package = source_module if path.name == "__init__.py" else source_module.rpartition(".")[0]
    imports: list[ImportEdge] = []
    aliases = _typing_aliases(tree.body)
    stack = [(node, False, aliases, aliases) for node in reversed(tree.body)]
    while stack:
        node, deferred, guards, enclosing_guards = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.extend(ImportEdge(target, node.lineno, deferred)
                           for target in _node_imports(node, source_package, modules))
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            children = node.body
            deferred = True
            arguments = node.args
            local_names = {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
            local_names.update(arg.arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None)
            guards = enclosing_guards = _typing_aliases(node.body, enclosing_guards)
            for name in local_names:
                guards.pop(name, None)
        elif isinstance(node, ast.ClassDef):
            children = node.body
            guards = _typing_aliases(node.body, enclosing_guards)
        elif isinstance(node, ast.If):
            value = _runtime_condition(node.test, guards)
            children = node.orelse if value is False else node.body
            if value is None:
                children = node.body + node.orelse
        else:
            # 只有语句容器能含 import，表达式无需遍历。
            children = [child for child in ast.iter_child_nodes(node)
                        if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case))]
        stack.extend((child, deferred, guards, enclosing_guards) for child in reversed(children))
    return imports


def _node_imports(node: ast.Import | ast.ImportFrom, source_package: str, modules: set[str]) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    parent = _resolve_import_from(source_package, node)
    if not parent:
        return []
    targets = set()
    for alias in node.names:
        candidate = f"{parent}.{alias.name}"
        targets.add(candidate if candidate in modules else parent)
    return sorted(targets)


def _resolve_import_from(source_package: str, node: ast.ImportFrom) -> str:
    module = str(node.module or "")
    if node.level <= 0:
        return module
    relative = "." * node.level + module
    try:
        return importlib.util.resolve_name(relative, source_package)
    except (ImportError, ValueError):
        return ""


def _boundary_code(source: str, target: str) -> str:
    if _in_package(target, "agent_py_agent.tests") or _in_package(target, "scripts"):
        return "PRODUCTION_IMPORTS_TEST_OR_SCRIPT"
    if is_dev_only_module(target):
        return "PRODUCTION_IMPORTS_DEV_HARNESS"
    if _in_package(source, "agent_py_agent.agent") and _in_package(target, "agent_py_agent.cli"):
        return "RUNTIME_IMPORTS_CLI"
    for rule in LAYER_RULES:
        if not _in_package(source, rule.source_prefix):
            continue
        if any(_in_package(target, prefix) for prefix in rule.forbidden_prefixes):
            return "LAYER_BOUNDARY_FORBIDDEN"
    return ""


def _in_package(module: str, package: str) -> bool:
    return module == package or module.startswith(package + ".")


def _package_rank(module: str) -> int | None:
    if _in_package(module, "agent_py_agent.cli"):
        return 4
    package = module.removeprefix("agent_py_agent.agent.").partition(".")[0]
    return PACKAGE_RANKS.get(package) if module.startswith("agent_py_agent.agent.") else None


def _rank_inversion(source: str, target: str) -> bool:
    source_rank = _package_rank(source)
    target_rank = _package_rank(target)
    return source_rank is not None and target_rank is not None and source_rank < target_rank


def _strong_components(graph: dict[str, set[str]]) -> list[frozenset[str]]:
    """迭代 Kosaraju，按缩点图的拓扑顺序产出组件。"""
    reverse: dict[str, set[str]] = {node: set() for node in graph}
    for source, targets in graph.items():
        for target in targets:
            reverse[target].add(source)

    seen = set()
    order = []
    for source in graph:
        if source in seen:
            continue
        seen.add(source)
        stack = [(source, iter(graph[source]))]
        while stack:
            node, neighbors = stack[-1]
            target = next(neighbors, None)
            if target is None:
                order.append(node)
                stack.pop()
            elif target not in seen:
                seen.add(target)
                stack.append((target, iter(graph[target])))

    remaining = set(graph)
    components = []
    for source in reversed(order):
        if source not in remaining:
            continue
        remaining.remove(source)
        parents = [source]
        component = {source}
        while parents:
            for parent in reverse[parents.pop()] & remaining:
                remaining.remove(parent)
                parents.append(parent)
                component.add(parent)
        components.append(frozenset(component))
    return components


def _cyclic_components(graph: dict[str, set[str]], components: list[frozenset[str]]) -> tuple[frozenset[str], ...]:
    return tuple(component for component in components
                 if len(component) > 1 or any(node in graph[node] for node in component))


def _eager_reachability(graph: dict[str, set[str]], components: list[frozenset[str]]) -> tuple[dict[str, int], list[int]]:
    # 每个组件用一位表示。逆拓扑合并一次下游可达集，无需为每条延迟边重新遍历全图。
    index = {node: number for number, component in enumerate(components) for node in component}
    reach = [1 << number for number in range(len(components))]
    for number in reversed(range(len(components))):
        for node in components[number]:
            for target in graph[node]:
                reach[number] |= reach[index[target]]
    return index, reach


def _graph_snapshot(imports: dict[str, tuple[str, list[ImportEdge]]]) -> ImportBaseline:
    eager: dict[str, set[str]] = {source: set() for source in imports}
    full: dict[str, set[str]] = {source: set() for source in imports}
    deferred = set()
    inversions = set()
    for source, (_, edges) in imports.items():
        for edge in edges:
            target = edge.target
            if _rank_inversion(source, target) and not _boundary_code(source, target):
                inversions.add((source, target))
            if target not in imports:
                continue
            full[source].add(target)
            if edge.deferred:
                deferred.add((source, target))
            else:
                eager[source].add(target)

    eager_components = _strong_components(eager)
    index, reach = _eager_reachability(eager, eager_components)
    closing = frozenset((source, target) for source, target in deferred
                        if target not in eager[source] and reach[index[target]] & (1 << index[source]))
    return ImportBaseline(
        _cyclic_components(eager, eager_components),
        _cyclic_components(full, _strong_components(full)),
        closing,
        frozenset(inversions),
    )


def _new_components(
    current: tuple[frozenset[str], ...], frozen: tuple[frozenset[str], ...],
) -> list[tuple[str, str]]:
    # 既有组件可以缩小或拆开，独立组件不能合并，也不能引入原本不在其中的模块。
    allowed = {node: component for component in frozen for node in component}
    findings = []
    for component in current:
        source = min(component)
        remaining = component - allowed.get(source, frozenset())
        if remaining:
            findings.append((source, min(remaining - {source}, default=source)))
    return findings


def _boundary_findings(
    imports: dict[str, tuple[str, list[ImportEdge]]], snapshot: ImportBaseline, baseline: ImportBaseline,
) -> list[ImportBoundaryFinding]:
    findings = []
    new_ranks = snapshot.rank_violations - baseline.rank_violations
    new_closing = snapshot.cycle_closing_deferred - baseline.cycle_closing_deferred
    for source, (path, edges) in imports.items():
        for edge in edges:
            pair = (source, edge.target)
            code = _boundary_code(*pair)
            if code and pair not in LEGACY_LAYER_EXCEPTIONS:
                findings.append(ImportBoundaryFinding(code, path, edge.target, edge.line))
            if pair in new_ranks:
                findings.append(ImportBoundaryFinding("IMPORT_PACKAGE_RANK_INVERSION", path, edge.target, edge.line))
            if edge.deferred and pair in new_closing:
                findings.append(ImportBoundaryFinding("NEW_CYCLE_CLOSING_DEFERRED_IMPORT", path, edge.target, edge.line))

    for current, frozen, code in (
        (snapshot.eager_components, baseline.eager_components, "NEW_EAGER_IMPORT_CYCLE"),
        (snapshot.full_components, baseline.full_components, "NEW_RUNTIME_IMPORT_COMPONENT"),
    ):
        for source, target in _new_components(current, frozen):
            findings.append(ImportBoundaryFinding(code, imports[source][0], target, 0))
    return sorted(findings, key=lambda item: (item.source, item.line, item.target, item.code))


def _prune_baseline(path: Path, snapshot: ImportBaseline, baseline: ImportBaseline) -> None:
    payload = snapshot.payload()
    if not path.is_file() or payload == baseline.payload():
        return
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check production import boundaries.")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--json", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--snapshot", action="store_true", help="输出当前图的基线形状，供审阅")
    group.add_argument("--prune-baseline", action="store_true", help="仅在检查通过后删除已消除的基线债务")
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()
    imports = _production_imports(root)
    snapshot = _graph_snapshot(imports)
    baseline = _load_baseline(root)
    findings = _boundary_findings(imports, snapshot, baseline)
    if args.prune_baseline and not findings:
        _prune_baseline(root / BASELINE_REL, snapshot, baseline)
    if args.snapshot:
        print(json.dumps(snapshot.payload(), ensure_ascii=False, indent=2))
    elif args.json:
        print(json.dumps([asdict(item) for item in findings], ensure_ascii=False, indent=2))
    else:
        print(f"IMPORT_BOUNDARIES findings={len(findings)} "
              f"eager_sccs={len(snapshot.eager_components)} runtime_sccs={len(snapshot.full_components)} "
              f"largest_scc={max(map(len, snapshot.full_components), default=0)} "
              f"cycle_closing_deferred={len(snapshot.cycle_closing_deferred)}")
        for item in findings:
            print(f"- {item.code}: {item.source}:{item.line} -> {item.target}")
        if not findings and not args.prune_baseline and snapshot.payload() != baseline.payload():
            print("有已消除的导入债务，可运行 --prune-baseline 收紧基线。")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
