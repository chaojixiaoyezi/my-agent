# LLM: Conveyor M00 / R3-G2（C2.2）：热路径静态触发器棘轮。3.14t 关闭 GIL 后，热路径上的零参 super()、冻结类
#   dataclasses.replace、默认形 json.dumps、动态 getattr/hasattr 名、文本模式 open/read_text/write_text、带时区
#   datetime.now、type(name, bases, ns)、函数内 class、函数内 Thread(...)、object.__setattr__ 都会在每次调用时
#   打到类型缓存/类型锁。本门禁对 R3 §3 的 HTTP poll / model chunk / tool turn / scheduler tick 路径前缀做 AST
#   扫描，与 hot_path_allowlist.json 逐键比较：计数超出（含新键）即失败；计数低于记录（陈旧条目）也失败，迫使
#   转换模块在同一提交里收紧棘轮。键不含行号，无关改动不会搅动白名单。
# 模块用途: 提供 G2 扫描器、HOT_PREFIXES/NESTED_CLASS_ONLY_PATHS 两个前缀元组与门禁测试，并核验 W0 原语的导入边界。
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import symtable
from collections import Counter, defaultdict
from importlib.util import resolve_name
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST_PATH = Path(__file__).with_name("hot_path_allowlist.json")

# R3 §3（bench/scan_paths.py）的四条热路径前缀，相对 agent_py_agent/；agent/tooling/base.py 在基线不存在，已省略。
HOT_PREFIXES: tuple[str, ...] = (
    # HTTP poll
    "agent/gateway_parts/http_",
    "agent/gateway_parts/bounded_http_server.py",
    "agent/gateway_parts/loop_threads.py",
    "agent/gateway_parts/client_",
    "agent/gateway_parts/status_",
    "agent/gateway_parts/request_event_",
    "agent/gateway_parts/control_service.py",
    "agent/gateway_parts/execution_control.py",
    "agent/gateway_parts/execution_target.py",
    "agent/gateway_parts/response_renderer.py",
    "agent/gateway_parts/http_input_receipt.py",
    # model chunk
    "agent/backends/",
    "agent/agent_core/tool_model_generation.py",
    "agent/conversation/decision_model_call.py",
    "agent/contracts/model_call_ledger.py",
    # tool turn
    "agent/agent_core/tool_loop/",
    "agent/tooling/registry.py",
    "agent/agent_core/tool_",
    "agent/tooling/tool_",
    "agent/tooling/models.py",
    "agent/tooling/runtime_contracts.py",
    "agent/contracts/tool_approval.py",
    # scheduler tick
    "cli/gateway_loops.py",
    "agent/conversation/wake_",
    "agent/conversation/scheduler",
    "agent/conversation/thread_scheduler",
    "agent/agent_core/orchestration/background/",
    "agent/gateway_parts/request_worker.py",
    "agent/gateway_parts/request_execution.py",
    # M12：实际剖析中命中的请求路径文件。
    "agent/settings/deployment_policy.py",
    "agent/agent_core/model/context_pressure.py",
    "agent/capability/_agents_contract_fields.py",
    "agent/memory_store/security.py",
    "agent/assets/descriptor.py",
    "agent/settings/config_layers.py",
    "agent/user_space/owner_policy.py",
    "agent/conversation/models.py",
)
# 只检查 nested_class 的精确文件路径（M13 追加 W16 的 13 个文件）；其余触发器不适用于这些文件。
NESTED_CLASS_ONLY_PATHS: tuple[str, ...] = (
    "agent/owner_snapshot_files.py",
    "agent/tooling/audit_requests_topic.py",
    "agent/capability/asset_evolution_routes.py",
    "agent/capability/skill_learning.py",
    "agent/capability/asset_evolution.py",
    "agent/memory_store/daily.py",
    "agent/memory_store/candidates.py",
    "agent/common/nofollow_fs.py",
    "agent/gateway_parts/native_subscription_source.py",
    "agent/gateway_parts/business_api.py",
    "agent/memory_archive/tool_output_retention.py",
    "agent/user_space/home_index_compact.py",
    "agent/conversation/runtime_reconciliation.py",
)
# R3 §3 原样列出、但基线 d9caa95af 下没有任何文件的调度前缀；前缀保留（日后出现文件即自动纳入扫描），只在前缀自检里豁免。
_R3_PREFIXES_WITHOUT_BASELINE_FILES = frozenset(("agent/conversation/scheduler", "agent/conversation/thread_scheduler"))

TRIGGERS: tuple[str, ...] = (
    "super0", "replace_on_fast_frozen", "json_dumps_default", "dyn_getattr", "dyn_hasattr", "text_open",
    "read_write_text", "aware_now", "type3", "nested_class", "thread_ctor", "object_setattr",
)
_REASON = re.compile(
    r"^(baseline-d9caa95af pending M\d{2}|baseline-d9caa95af outside conveyor scope"
    r"|cold-path: .+|cooperative-mro: .+|slots-incompatible: .+)$"
)
_TEXT_OPEN_CALLEES = frozenset(("open", "io.open", "builtins.open", "os.fdopen", "codecs.open"))
_MODE_CHARACTERS = frozenset("rwxabt+")
_DUMPS_SEPARATORS = ((",", ":"), (", ", ": "))
_W0_PRIMITIVES = (
    "agent/common/hot_json.py",
    "agent/common/fast_time.py",
    "agent/common/fast_dataclass.py",
    "agent/common/direct_socket_io.py",
    "agent/common/process_spawn.py",
    "agent/concurrency/lifo_work_queue.py",
    "agent/concurrency/work_item_pool.py",
)
_W0_FORBIDDEN_IMPORTS = ("agent_py_agent.agent.gateway_parts", "agent_py_agent.agent.agent_core", "agent_py_agent.cli")


# 函数用途: 收集模块内全部 import 别名（含函数内 import），映射到规范点分名。
def _import_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    aliases[head] = head
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


# 函数用途: 把 Name/Attribute 链还原成点分名；其它表达式返回 None。
def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


# 函数用途: 判断表达式是否为字符串常量。
def _is_str_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


# 函数用途: 默认形 json.dumps：只有一个位置参数，关键字只含 ensure_ascii/sort_keys/标准两种 separators。
def _default_shaped_dumps(node: ast.Call) -> bool:
    if len(node.args) != 1 or isinstance(node.args[0], ast.Starred):
        return False
    for keyword in node.keywords:
        if keyword.arg in ("ensure_ascii", "sort_keys"):
            continue
        if keyword.arg == "separators":
            try:
                value = ast.literal_eval(keyword.value)
            except Exception:  # noqa: BLE001 - 非字面量分隔符不是默认形
                return False
            if isinstance(value, (tuple, list)) and tuple(value) in _DUMPS_SEPARATORS:
                continue
        return False
    return True


# 函数用途: 取 open 类调用的 mode 实参（位置下标或 mode= 关键字）；缺省返回 None。
def _mode_argument(node: ast.Call, position: int) -> ast.AST | None:
    if len(node.args) > position:
        return node.args[position]
    return next((keyword.value for keyword in node.keywords if keyword.arg == "mode"), None)


# 类用途: 单文件 AST 访问器，按 Python 风格限定名（Cls.method、outer.<locals>.inner、<module>）累计触发器次数。
class _TriggerScanner(ast.NodeVisitor):
    def __init__(self, tree: ast.AST, triggers: frozenset[str]) -> None:
        self.counts: Counter[tuple[str, str]] = Counter()
        self._aliases = _import_aliases(tree)
        self._triggers = triggers
        self._scopes: list[tuple[str, str]] = []
        self._lambda_depth = 0

    def _qualname(self) -> str:
        parts: list[str] = []
        for name, kind in self._scopes:
            parts.append(name)
            if kind == "function":
                parts.append("<locals>")
        if parts and parts[-1] == "<locals>":
            parts.pop()
        return ".".join(parts) or "<module>"

    def _in_function(self) -> bool:
        return self._lambda_depth > 0 or any(kind == "function" for _name, kind in self._scopes)

    def _add(self, trigger: str) -> None:
        if trigger in self._triggers:
            self.counts[(self._qualname(), trigger)] += 1

    def _canonical(self, node: ast.AST) -> str | None:
        dotted = _dotted(node)
        if dotted is None:
            return None
        head, _, rest = dotted.partition(".")
        target = self._aliases.get(head, head)
        return f"{target}.{rest}" if rest else target

    def _visit_signature(self, args: ast.arguments) -> None:
        for default in [*args.defaults, *(item for item in args.kw_defaults if item is not None)]:
            self.visit(default)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:  # noqa: N802 - ast 回调名
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_signature(node.args)
        self._scopes.append((node.name, "function"))
        for statement in node.body:
            self.visit(statement)
        self._scopes.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815 - ast 回调名

    def visit_Lambda(self, node: ast.Lambda) -> None:  # noqa: N802 - ast 回调名
        self._visit_signature(node.args)
        self._lambda_depth += 1
        self.visit(node.body)
        self._lambda_depth -= 1

    def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802 - ast 回调名
        for expression in [*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)]:
            self.visit(expression)
        if self._in_function():
            self._add("nested_class")
        self._scopes.append((node.name, "class"))
        for statement in node.body:
            self.visit(statement)
        self._scopes.pop()

    def visit_Compare(self, node: ast.Compare) -> None:  # noqa: N802 - ast 回调名
        if self._in_function():
            for operation, operand in zip(node.ops, node.comparators):
                if isinstance(operation, (ast.In, ast.NotIn)):
                    name = self._canonical(operand) or ""
                    if name.startswith("os.supports_") and name.count(".") == 1:
                        self._add("runtime_os_supports")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802 - ast 回调名
        func = node.func
        name = self._canonical(func)
        starred = any(isinstance(argument, ast.Starred) for argument in node.args)
        if name == "super" and not node.args and not node.keywords:
            self._add("super0")
        elif name == "dataclasses.replace":
            self._add("replace_on_fast_frozen")
        elif name == "json.dumps":
            if _default_shaped_dumps(node):
                self._add("json_dumps_default")
        elif name in ("getattr", "hasattr"):
            if len(node.args) >= 2 and not starred and not _is_str_constant(node.args[1]):
                self._add(f"dyn_{name}")
        elif name in _TEXT_OPEN_CALLEES:
            mode = _mode_argument(node, 1)
            if not (_is_str_constant(mode) and "b" in mode.value):
                self._add("text_open")
        elif name == "type":
            if len(node.args) == 3 and not starred:
                self._add("type3")
        elif name == "threading.Thread":
            if self._in_function():
                self._add("thread_ctor")
        elif name == "object.__setattr__":
            self._add("object_setattr")
        elif isinstance(func, ast.Attribute):
            if func.attr in ("read_text", "write_text"):
                self._add("read_write_text")
            elif func.attr == "open" and name not in ("os.open",):
                # Path.open 等方法：只认显式文本模式串，避免把 opener.open(request)、zip.open(name) 误计。
                mode = _mode_argument(node, 0)
                if _is_str_constant(mode) and mode.value and set(mode.value) <= _MODE_CHARACTERS \
                        and "b" not in mode.value:
                    self._add("text_open")
            elif func.attr == "now" and self._canonical(func.value) == "datetime.datetime":
                if node.args or any(keyword.arg == "tz" for keyword in node.keywords):
                    self._add("aware_now")
        self.generic_visit(node)


# 函数用途: 扫描一段源码，返回 {(限定名, 触发器): 次数}。
def scan_source(source: bytes | str, triggers: frozenset[str] = frozenset(TRIGGERS)) -> Counter:
    tree = ast.parse(source)
    scanner = _TriggerScanner(tree, triggers)
    scanner.visit(tree)
    return scanner.counts


# 函数用途: 列出 agent/ 与 cli/ 下的全部 .py 相对路径（posix 形式、排序稳定）。
def _package_files(package_root: Path) -> list[str]:
    files = []
    for top in ("agent", "cli"):
        for path in sorted((package_root / top).rglob("*.py")):
            if "__pycache__" not in path.parts:
                files.append(path.relative_to(package_root).as_posix())
    return files


# 函数用途: 按 HOT_PREFIXES（全部触发器）与 NESTED_CLASS_ONLY_PATHS（仅 nested_class）扫描，返回 {键: 次数}。
def scan_hot_paths(package_root: Path = PACKAGE_ROOT) -> dict[str, int]:
    observed: dict[str, int] = {}
    for relative in _package_files(package_root):
        if relative.startswith(HOT_PREFIXES):
            triggers = frozenset(TRIGGERS)
        elif relative in NESTED_CLASS_ONLY_PATHS:
            triggers = frozenset(("nested_class",))
        else:
            continue
        for (qualname, trigger), count in scan_source((package_root / relative).read_bytes(), triggers).items():
            observed[f"{relative}::{qualname}::{trigger}"] = count
    return observed


# 函数用途: 读取白名单 JSON（version 1）。
def _load_allowlist() -> dict:
    return json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))


def test_hot_prefixes_each_match_files():
    files = _package_files(PACKAGE_ROOT)
    missing = {prefix for prefix in HOT_PREFIXES if not any(path.startswith(prefix) for path in files)}
    assert missing <= _R3_PREFIXES_WITHOUT_BASELINE_FILES, sorted(missing - _R3_PREFIXES_WITHOUT_BASELINE_FILES)
    assert all(path in files for path in NESTED_CLASS_ONLY_PATHS)


def test_allowlist_is_canonical_with_well_formed_reasons():
    allowlist = _load_allowlist()
    assert allowlist.get("version") == 1 and set(allowlist) == {"version", "entries"}
    text = ALLOWLIST_PATH.read_text(encoding="utf-8")
    assert text == json.dumps(allowlist, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    for key, entry in allowlist["entries"].items():
        path, qualname, trigger = key.split("::")
        assert path and qualname and trigger in TRIGGERS, key
        assert set(entry) == {"count", "reason"}, key
        assert isinstance(entry["count"], int) and entry["count"] > 0, key
        assert _REASON.match(entry["reason"]), (key, entry["reason"])


def test_no_new_or_increased_hot_path_triggers():
    allowed = {key: entry["count"] for key, entry in _load_allowlist()["entries"].items()}
    observed = scan_hot_paths()
    exceeded = {key: (count, allowed.get(key, 0)) for key, count in sorted(observed.items())
                if count > allowed.get(key, 0)}
    assert not exceeded, "热路径新增触发器（键: (实测, 白名单)）——按 C3 转换或带理由登记：\n" + "\n".join(
        f"  {key}: {pair}" for key, pair in exceeded.items())


def test_no_stale_allowlist_entries():
    allowed = {key: entry["count"] for key, entry in _load_allowlist()["entries"].items()}
    observed = scan_hot_paths()
    stale = {key: (observed.get(key, 0), count) for key, count in sorted(allowed.items())
             if observed.get(key, 0) < count}
    assert not stale, "白名单陈旧（键: (实测, 白名单)）——同一提交里收紧计数或删除条目：\n" + "\n".join(
        f"  {key}: {pair}" for key, pair in stale.items())


def test_scanner_counts_each_trigger_and_ignores_safe_forms():
    source = '''
import json, threading, dataclasses as dc, datetime as dt
from dataclasses import replace
from datetime import datetime, timezone
from json import dumps as jd
from threading import Thread

class Model(Base):
    def method(self, name, path):
        super().method()
        super(Model, self).method()
        replace(self, a=1)
        dc.replace(self, a=1)
        json.dumps(self)
        jd(self, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        json.dumps(self, indent=2)
        json.dumps(self, default=str)
        json.dumps(self, separators=(",", ": "))
        getattr(self, name)
        getattr(self, "literal")
        hasattr(self, name)
        open(path)
        open(path, "rb")
        open(path, mode="w")
        path.open("a", encoding="utf-8")
        path.open("rb")
        opener.open(request)
        path.read_text()
        path.write_text("x")
        datetime.now(timezone.utc)
        dt.datetime.now(tz=timezone.utc)
        datetime.now()
        type("X", (), {})
        type(self)
        Thread(target=print)
        object.__setattr__(self, "a", 1)

        class Inner:
            pass

        return lambda: threading.Thread(target=print)

T = threading.Thread(target=print)
'''
    counts = scan_source(source)
    assert dict(counts) == {
        ("Model.method", "super0"): 1,
        ("Model.method", "replace_on_fast_frozen"): 2,
        ("Model.method", "json_dumps_default"): 2,
        ("Model.method", "dyn_getattr"): 1,
        ("Model.method", "dyn_hasattr"): 1,
        ("Model.method", "text_open"): 3,
        ("Model.method", "read_write_text"): 2,
        ("Model.method", "aware_now"): 2,
        ("Model.method", "type3"): 1,
        ("Model.method", "thread_ctor"): 2,
        ("Model.method", "object_setattr"): 1,
        ("Model.method", "nested_class"): 1,
    }
    nested = scan_source("def outer():\n    def inner():\n        class C:\n            pass\n",
                         frozenset(("nested_class",)))
    assert dict(nested) == {("outer.<locals>.inner", "nested_class"): 1}


def test_w0_primitives_import_no_runtime_layers():
    for relative in _W0_PRIMITIVES:
        module = "agent_py_agent." + relative[:-3].replace("/", ".")
        package = module.rpartition(".")[0]
        tree = ast.parse((PACKAGE_ROOT / relative).read_bytes())
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = (importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                        if node.level else (node.module or ""))
                targets = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            for target in targets:
                if target.split(".")[0] in ("agent", "cli"):
                    target = "agent_py_agent." + target
                assert not any(target == prefix or target.startswith(prefix + ".")
                               for prefix in _W0_FORBIDDEN_IMPORTS), (relative, target)


def _runtime_os_supports_hits(root: Path):
    hits = {}
    for relative in _package_files(root):
        source = (root / relative).read_bytes()
        if b"supports_" not in source:
            continue
        for (qualname, _), count in scan_source(source, frozenset(("runtime_os_supports",))).items():
            hits[(relative, qualname)] = count
    return hits


def test_production_functions_use_cached_os_supports():
    assert not (hits := _runtime_os_supports_hits(PACKAGE_ROOT)), hits


def test_runtime_os_supports_scanner_distinguishes_queries_and_replacements():
    source = """
import os as platform
from os import supports_fd as fd_ops
READY = all(f in platform.supports_dir_fd for f in (platform.open, platform.stat))
class Imported:
    supports = platform.open in fd_ops
def outer(eager=platform.open in platform.supports_dir_fd):
    def window(f):
        return (x for x in f if x not in fd_ops)
    async def downstream(f):
        return f in platform.supports_fd in (fd_ops,)
    return lambda f: f in platform.supports_fd
def script():
    return "return os.open in os.supports_dir_fd"
def replacement():
    setattr(platform, "supports_fd", set())
"""
    assert dict(scan_source(source, frozenset(("runtime_os_supports",)))) == {
        ('outer.<locals>.window', 'runtime_os_supports'): 1,
        ('outer.<locals>.downstream', 'runtime_os_supports'): 1,
        ('outer', 'runtime_os_supports'): 1,
    }


_MUTATORS = frozenset(["add", "remove", "discard", "pop", "clear", "update", "difference_update", "intersection_update", "symmetric_difference_update", "__ior__", "__iand__", "__isub__", "__ixor__"])


_SET_OPERATORS = (ast.BitOr, ast.BitAnd, ast.BitXor, ast.Sub)


def _assignments(node):
    if isinstance(node, ast.Assign):
        return ((target, node.value) for target in node.targets)
    if isinstance(node, ast.AnnAssign):
        return ((node.target, node.value),)
    return ()


def _mutable(value):
    while isinstance(value, ast.BinOp) and isinstance(value.op, _SET_OPERATORS):
        value = value.left
    return (isinstance(value, (ast.Set, ast.SetComp))
            or isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "set")


def _scoped_nodes(tree, table, scopes=()):
    # 同名局部变量的写入不能证明模块集合可变，用编译器的词法作用域辨别它们。
    blocks = {(child.get_name(), child.get_lineno()): child for child in table.get_children()}

    def visit(node):
        yield node, scopes
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            name = "lambda" if isinstance(node, ast.Lambda) else node.name
            body = (node.body,) if isinstance(node, ast.Lambda) else node.body
            if child := blocks.get((name, node.lineno)):
                yield from _scoped_nodes(body, child, (*scopes, child))
            for field, value in ast.iter_fields(node):
                if field != "body" and isinstance(value, ast.AST):
                    yield from visit(value)
                elif field != "body" and isinstance(value, list):
                    for item in value:
                        if isinstance(item, ast.AST):
                            yield from visit(item)
        else:
            for child in ast.iter_child_nodes(node):
                yield from visit(child)

    for node in tree:
        yield from visit(node)


def _reference(node, module, scopes):
    if isinstance(node, ast.Attribute):
        base = _reference(node.value, module, scopes)
        return f"{base}.{node.attr}" if base else ""
    if isinstance(node, ast.Name):
        for scope in reversed(scopes):
            if node.id in scope.get_identifiers():
                name = scope.lookup(node.id)
                if name.is_global():
                    break
                if name.is_local():
                    return f"{module}.<{scope.get_id()}>.{node.id}"
        return f"{module}.{node.id}"
    return ""


def readonly_module_sets(sources):
    """记录可见写调用及导入别名，返回缺少写入证据的模块集合及行号。"""
    candidates, aliases, writes = {}, defaultdict(set), set()
    for path, source in sources:
        module = path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
        package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
        tree = ast.parse(source, filename=path)
        for node in tree.body:
            for name, value in _assignments(node):
                if isinstance(name, ast.Name) and _mutable(value):
                    candidates[f"{module}.{name.id}"] = (path, name.id, name.lineno)
        for node, scopes in _scoped_nodes(tree.body, symtable.symtable(source, path, "exec")):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                target = ""
                if isinstance(node, ast.ImportFrom):
                    requested = "." * node.level + (node.module or "")
                    target = (resolve_name(requested, package) if node.level else requested) + "."
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    origin = alias.name if target or alias.asname else name
                    local = _reference(ast.Name(id=name), module, scopes)
                    aliases[local].add(target + origin)
            for name, value in _assignments(node):
                if isinstance(name, ast.Name) and (origin := _reference(value, module, scopes)):
                    aliases[_reference(name, module, scopes)].add(origin)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATORS:
                target = _reference(node.func.value, module, scopes)
                if target in (f"{module}.set", f"{module}.builtins.set") and node.args:
                    target = _reference(node.args[0], module, scopes)
                if target:
                    writes.add(target)
            if isinstance(node, ast.AugAssign) and isinstance(node.op, _SET_OPERATORS):
                writes.add(_reference(node.target, module, scopes))
    # 部分别名指回自身；一条写入证据只展开每个别名前缀一次。
    for written in writes:
        pending, expanded = [written], set()
        while pending:
            name = pending.pop()
            candidates.pop(name, None)
            prefix, suffix = name, ""
            while prefix:
                if prefix in aliases and prefix not in expanded:
                    expanded.add(prefix)
                    pending.extend(origin + suffix for origin in aliases[prefix])
                prefix, mark, tail = prefix.rpartition(".")
                suffix = mark + tail + suffix
    return sorted(candidates.values())


def test_visible_mutation_does_not_escape_lexical_scope():
    first = """KEEP = {'x'}
ACTIVE = set()
REMOTE = {'stored'}
def unrelated(self):
    KEEP = set()
    KEEP.clear()
    self.KEEP.add(1)
def read():
    return getattr(KEEP, 'add')
"""
    second = """from . import a as shared
from .a import REMOTE as alias
def write():
    shared.ACTIVE.add(1)
    local = alias
    local |= {'new'}
    local = local.child
    local.active.add(1)
"""
    assert readonly_module_sets((("pkg/a.py", first), ("pkg/b.py", second))) == [("pkg/a.py", "KEEP", 1)]


def test_production_module_sets_have_a_writer():
    sources = (("agent_py_agent/" + path, (PACKAGE_ROOT / path).read_bytes()) for path in _package_files(PACKAGE_ROOT))
    assert not (hits := readonly_module_sets(sources)), hits


def test_supports_dir_fd_has_no_per_call_set_membership():
    import dis
    from types import CodeType

    from agent_py_agent.agent.common.nofollow_fs import _supports_dir_fd

    # 老实现把查询藏在 all() 的生成器里，外层字节码本身看不到 CONTAINS_OP。
    for _ in range(64):
        _supports_dir_fd()
    pending = [_supports_dir_fd.__code__]
    while pending:
        code = pending.pop()
        ops = [op.opname for op in dis.get_instructions(code, adaptive=True) if op.opname.startswith("CONTAINS_OP")]
        assert not ops, (code.co_name, ops)
        pending.extend(item for item in code.co_consts if isinstance(item, CodeType))


_REFERENCE_DIR_FD_SUPPORTED = all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.mkdir, os.rename, os.unlink))


def _reference_dir_fd():
    return _REFERENCE_DIR_FD_SUPPORTED


def test_supports_dir_fd_throughput_with_sixteen_threads(request):
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from statistics import median
    from threading import Barrier
    from time import perf_counter

    from agent_py_agent.agent.common.nofollow_fs import _supports_dir_fd

    assert _supports_dir_fd() is _reference_dir_fd()

    def rate(call, workers):
        ready = Barrier(workers)

        def sample(_):
            fn, clock = call, perf_counter
            assert fn() is _REFERENCE_DIR_FD_SUPPORTED
            ready.wait(timeout=10)
            start = clock()
            count = 0
            while clock() - start < 0.16:
                for _ in range(256):
                    fn()
                count += 256
            return count, start, clock()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            spans = list(pool.map(sample, range(workers)))
        return sum(n for n, _, _ in spans) / (max(end for _, _, end in spans) - min(start for _, start, _ in spans))

    # 每轮在同一进程里相邻测量实现与对照（1 与 16 线程，交替先后），按轮算"实现扩展倍数 / 对照扩展倍数"，取中位数。
    # 4 vCPU 跑机上对照本身只有约 1.5–2.2 倍，绝对倍数下限量的是跑机核数而不是实现；每次调用查共享 set 的旧实现
    #   在 16 线程下互相排队，按轮效率约 0.04–0.28，正常实现约 0.6–1.4。
    free_threaded_multicore = not getattr(sys, "_is_gil_enabled", lambda: True)() and (os.cpu_count() or 1) >= 4
    actual_samples, control_samples, efficiencies = defaultdict(list), defaultdict(list), []
    measurements = ((_supports_dir_fd, actual_samples), (_reference_dir_fd, control_samples))
    for round_index in range(9):
        forward = round_index % 2 == 0
        current = {}
        for workers in ((1, 16) if forward else (16, 1)):
            for call, samples in (measurements if forward else measurements[::-1]):
                current[call, workers] = rate(call, workers)
                samples[workers].append(current[call, workers])
        efficiencies.append((current[_supports_dir_fd, 16] / current[_supports_dir_fd, 1])
                            / (current[_reference_dir_fd, 16] / current[_reference_dir_fd, 1]))
        # 至少三轮；多核无 GIL 解释器再等对照真的表现出并行余量（至多九轮），余量不足时效率比分辨不出排队。
        control_factor = median(control_samples[16]) / median(control_samples[1])
        if round_index >= 2 and (not free_threaded_multicore or control_factor > 1.5):
            break
    actual = {workers: median(values) for workers, values in actual_samples.items()}
    control = {workers: median(values) for workers, values in control_samples.items()}
    speedup = actual[16] / actual[1]
    reference_speedup = control[16] / control[1]
    efficiency = median(efficiencies)
    # 两端都核验实际调用率；仅无 GIL 的多核解释器应表现出并行加速。
    for key, value in (("dir_fd_rate_1", actual[1]), ("dir_fd_rate_16", actual[16]),
                       ("dir_fd_ratio_16_to_1", speedup), ("dir_fd_control_factor", reference_speedup),
                       ("dir_fd_paired_efficiency", efficiency), ("dir_fd_rounds", len(efficiencies))):
        request.node.user_properties.append((key, value))
    print(f"nofollow _supports_dir_fd rate 1={actual[1]:.0f}, 16={actual[16]:.0f}, "
          f"ratio={speedup:.3f}x, reference={reference_speedup:.3f}x, "
          f"paired efficiency={efficiency:.3f} over {len(efficiencies)} rounds")
    assert all(rate > 0 for rates in (actual, control) for rate in rates.values())
    if free_threaded_multicore and reference_speedup > 1.5:
        assert efficiency >= 0.5, (efficiencies, actual, control)
    elif not getattr(sys, "_is_gil_enabled", lambda: True)():
        assert speedup >= reference_speedup / 2, (actual, control)
