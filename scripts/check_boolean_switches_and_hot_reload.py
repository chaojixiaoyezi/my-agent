#!/usr/bin/env python3
"""Boolean-switch Binary Law + hot-reload gate (AST, shipped config and isolated runtime checks).

Binary Law (opus-boolean-switch-binary-law-audit, anchor main@09114315c):
  State A  a real runtime policy toggle: config field + shipped YAML key + parameter_registry entry,
           classified by its field metadata, refreshed by refresh_live_switches() at the hook points,
           never frozen at construction time. Registry display reflects the declared effect.
           Deployment-tier toggles are projected from the same field metadata; they stay
           writable only by the deployment file / `my-agent config set` (CLI_DEPLOYMENT_WRITABLE_KEYS),
           never by /settings or the model.
           Explicitly restart-bound deployment settings follow their declared startup effect
           and remain outside live switches, model and /settings writers.
  State B  internal performance / cache / index / connection reuse / bounded scan / dead switch:
           no switch and no slow fallback. A parameter kept for signature compatibility defaults to the
           fast value, and production callers never pass the slow value.

Exit codes: 0 clean (or only baselined violations), 1 new violations / baseline misuse, 2 gate cannot
inspect field policy or complete its runtime check.

Usage:
  python3 scripts/check_boolean_switches_and_hot_reload.py            # CI / pre-push (baseline aware)
  python3 scripts/check_boolean_switches_and_hot_reload.py --strict   # ignore baseline
  python3 scripts/check_boolean_switches_and_hot_reload.py --json     # machine readable report
  python3 scripts/check_boolean_switches_and_hot_reload.py --prune-baseline   # drop fixed entries only
  python3 scripts/check_boolean_switches_and_hot_reload.py --write-baseline   # only when no baseline exists
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from importlib import import_module
from pathlib import Path

PKG = "agent_py_agent"
BASELINE_REL = "agent_py_agent/tests/fixtures/boolean_switch_pending_fixes.json"
BASELINE_SCHEMA = "boolean_switch_pending_fixes.v1"

CONFIG_CLASSES = {
    "agent_py_agent/agent/settings/config.py": (
        "AgentConfig", "_HomeProviderConfigFields", "_ToolConfigFields", "_RuntimeBudgetConfigFields"),
    "agent_py_agent/agent/settings/capability_config.py": ("CapabilityConfig",),
    "agent_py_agent/agent/settings/deployment_policy.py": ("RuntimeGuardPolicy",),
}
FAMILY = {
    "agent_py_agent/agent/settings/config.py": "agent",
    "agent_py_agent/agent/settings/capability_config.py": "capability",
    "agent_py_agent/agent/settings/deployment_policy.py": "runtime_guard",
}
YAML_FILES = {
    "agent": "agent_py_agent/config/agent_config.yaml",
    "capability": "agent_py_agent/config/capability_config.yaml",
}
LIVE_MODULE = "agent_py_agent/agent/settings/live_switches.py"
REGISTRY = "agent_py_agent/agent/settings/parameter_registry.py"
CHANGES = "agent_py_agent/agent/settings/parameter_changes.py"
UCC = "agent_py_agent/agent/settings/user_config_capability.py"

# Closed State-B config switches (AgentConfig family + ToolRegistryParams). Each must disappear from the
# dataclass, the shipped YAML, the registry key lists and every production read.
STATE_B_CONFIG_KEYS = {
    "decision_connection_reuse_enabled": "connection reuse (P1: default False pays a TLS/proxy handshake per decision call)",
    "sqlite_connection_reuse": "connection reuse",
    "background_tick_cheap_checks": "cheap wake-probe switch for the background tick",
    "local_store_fts_enabled": "FTS index switch (LocalStore(enable_fts=True) stays the constructor default)",
    "thread_prompt_prefix_freeze_enabled": "prompt-cache prefix stability; persona deltas still reach the model",
    "tool_default_deferral_enabled": "tool catalog deferral (context economy); fast path is always-on",
    "memory_context_calibration_carry_enabled": "owner calibration-ratio cache carry",
    "catalog_default_deferral_enabled": "ToolRegistryParams mirror of tool_default_deferral_enabled",
    "catalog_show_truncated_notice": "dead ToolRegistryParams switch (config key already deleted, fixed on)",
}
# Fast-path vocabulary: a bool whose True value selects the cheap path. Slow-path vocabulary: True = slow.
FAST_TOKENS = frozenset({
    "cheap", "bounded", "budget", "lazy", "defer", "deferral", "reuse", "pool", "pooled", "cache", "cached",
    "caching", "fts", "prefetch", "memo", "memoize", "memoized", "incremental", "keepalive", "freeze", "fast",
})
SLOW_TOKENS = frozenset({"eager", "uncached", "rescan", "fullscan"})
SLOW_NAMES = frozenset({"include_archives", "full_scan", "force_full_scan", "no_cache", "bypass_cache",
                        "force_rescan", "eager_handlers", "eager_connect"})
# Pure fast-path parameters: production callers may only omit them or pass literal True.
PURE_FAST_PARAMS = frozenset({"cheap_checks", "bounded", "scan_budget", "lazy_handlers", "defer_mcp_connect"})

# Semantic names that share fast-path vocabulary but change observable behaviour (closed, with reasons).
SEMANTIC_NAME_EXCEPTIONS = {
    "tool_discovery_cache_pin_enabled": "wire-protocol tool schema delivery mode: inline schema in tool_search result vs mutating native tools mid-segment",
    "anthropic_prompt_cache_enabled": "provider wire-compat: some Anthropic-compatible endpoints reject cache_control; model-profile scoped",
    "owner_quota_policy_available": "capability fact, not an optimisation",
    "budget_exhausted": "result state, not a switch",
    "cache_suspected": "model-call ledger diagnostic fact, not a switch",
}
# Semantic function parameters (file, qualname, param) -> reason. Closed: adding one is a reviewed change.
_A = "agent_py_agent/agent/"
SEMANTIC_PARAM_ALLOWLIST: dict[tuple[str, str, str], str] = {
    (_A + "artifacts/shell_protection.py", "reconcile_shell_artifacts", "defer_unchanged_cleanup"):
        "artifact cleanup timing chosen by the caller; not output-equivalent",
    (_A + "backends/anthropic_prompt_cache.py", "anthropic_messages_with_optional_cache", "stable_system_cache_active"):
        "caller-supplied fact about the request's cache segment",
    (_A + "backends/anthropic_prompt_cache.py", "anthropic_native_payload_with_cache", "stable_system_cache_active"):
        "caller-supplied fact about the request's cache segment",
    (_A + "backends/gateway_helpers.py", "provider_attempt_observer", "cache_diagnostics"):
        "observability output selector for one provider thread",
    (_A + "backends/responses_ws_pool.py", "cache_usage", "incremental"):
        "describes the response mode being accounted",
    (_A + "conversation/agent_thread.py", "prepare_subagent_thread_turn", "defer_compact"):
        "compaction timing contract owned by the caller",
    (_A + "memory_store/decision_recall.py", "supplement_recalled_memories", "defer_access"):
        "access bookkeeping ownership moves to the caller; not output-equivalent",
    (_A + "runtime_db/repository.py", "RuntimeRepository.create_attempt", "reuse_pending"):
        "idempotent attempt-reuse semantics",
    (_A + "gateway_parts/request_history.py", "append_gateway_conversation_message", "defer_index_pending"):
        "request admission propagates index progress to the queue; delivery repair owns its own retry",
    ("agent_py_agent/cli/chat_parts/tui_runtime.py", "TuiRuntime.begin_turn", "defer_assistant_display"): "UI display ordering",
    ("agent_py_agent/cli/chat_parts/tui_runtime.py", "TuiTurnEventAdapter.__init__", "defer_assistant_display"): "UI display ordering",
}
# Module-level bool constants that are real CLI defaults (overridable by flags), not switches.
MODCONST_ALLOWLIST: dict[tuple[str, str], str] = {}
# Production reads of live switches at construction time that are legitimate (topology facts, validation).
SNAP_ALLOWLIST: dict[tuple[str, str, str], str] = {}

# Construction-time functions whose reads freeze a live switch for the lifetime of the agent.
CONSTRUCTION_FUNCS = frozenset({
    ("agent_py_agent/agent/core.py", "_build_tool_registry"),
    ("agent_py_agent/agent/core.py", "_register_orchestration_tools"),
    ("agent_py_agent/agent/core.py", "_initialize_agent_construction"),
    ("agent_py_agent/agent/core.py", "_tool_registry_mcp_servers"),
})
SNAP_HELPERS = frozenset({"_audit_enabled"})
SETTINGS_WRITERS = ("set_parameter", "reset_parameter", "revert_change")
HOOKS = (
    ("agent_py_agent/agent/agent_core/runtime_mixin.py", "_run_once_with_params"),
    ("agent_py_agent/agent/auth/manager.py", None),
    ("agent_py_agent/cli/daemon.py", None),
)
HOOK_NAME = "refresh_live_switches"
CLI_WRITABLE_KEYS = "CLI_DEPLOYMENT_WRITABLE_KEYS"
PARAM_CLASS_RE = re.compile(r"(Params|Policy|Options|Settings|Config)$")
MODCONST_RE = re.compile(r"(^|_)(ENABLED|ENABLE|DISABLED|DISABLE)$")
ID_RE = re.compile(r"^[A-Z]-[A-Z-]+\|[^|]+\|[^|]*\|[^|]+$")


class GateError(Exception):
    pass


@dataclass(frozen=True)
class Violation:
    rule: str
    file: str
    scope: str
    name: str
    message: str

    @property
    def id(self) -> str:
        return f"{self.rule}|{self.file}|{self.scope}|{self.name}"


def tokens(name: str) -> set[str]:
    return {part for part in name.lower().strip("_").split("_") if part}


def fast_named(name: str) -> bool:
    return name in PURE_FAST_PARAMS or bool(tokens(name) & FAST_TOKENS)


def slow_named(name: str) -> bool:
    parts = tokens(name)
    return name in SLOW_NAMES or bool(parts & SLOW_TOKENS) or {"full", "scan"} <= parts


class Repo:
    def __init__(self, root: Path):
        self.root = root
        self._trees: dict[str, ast.Module | None] = {}

    def exists(self, rel: str) -> bool:
        return (self.root / rel).is_file()

    def tree(self, rel: str, *, keep: bool = True) -> ast.Module | None:
        if rel in self._trees:
            return self._trees[rel]
        try:
            tree = ast.parse((self.root / rel).read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError):
            tree = None
        if keep:
            self._trees[rel] = tree
        return tree

    def production_files(self) -> list[str]:
        out = []
        for directory, subdirs, files in os.walk(self.root / PKG):
            subdirs[:] = [name for name in subdirs if name != "tests"]
            prefix = Path(directory).relative_to(self.root).as_posix()
            out.extend(f"{prefix}/{name}" for name in files if name.endswith(".py"))
        return sorted(out)

def class_bool_fields(tree: ast.Module | None, class_names: tuple[str, ...]) -> list[dict]:
    if tree is None:
        return []
    return [
        field
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name in class_names
        for field in _bool_fields(node)
    ]


_BOOLEAN_POLICY_MARKERS = ("host_only", "live", "effect", "deployment", "host_capability",
                           "cli_deployment_write", "settings_write", "read_on_use")


def _boolean_policy(node: ast.expr, *, key: str) -> dict:
    if not isinstance(node, ast.Dict) or not all(isinstance(item, ast.Constant) for item in node.keys):
        raise GateError(f"{key}: dataclass policy requires a literal metadata mapping")
    metadata = {tag.value: value for tag, value in zip(node.keys, node.values, strict=True)}
    result = {"tunable": "tunable_validate" in metadata}
    for name in _BOOLEAN_POLICY_MARKERS:
        value = metadata.get(name)
        if value is None:
            continue
        required_type = str if name == "effect" else bool
        if not isinstance(value, ast.Constant) or type(value.value) is not required_type:
            raise GateError(f"{key}: dataclass metadata {name} requires a literal {required_type.__name__}")
        result[name] = value.value
    return result


def _bool_fields(node: ast.ClassDef) -> list[dict]:
    out = []
    for item in node.body:
        if not (isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)):
            continue
        ann = ast.unparse(item.annotation)
        value = item.value
        options = {kw.arg: kw.value for kw in value.keywords} if (
            isinstance(value, ast.Call) and getattr(value.func, "id", "") == "field"
        ) else {}
        default = options.get("default", value)
        default = default.value if isinstance(default, ast.Constant) else None
        if ann not in {"bool", "bool | None", "Optional[bool]"} and not isinstance(default, bool):
            continue
        policy = _boolean_policy(options["metadata"], key=f"{node.name}.{item.target.id}") if "metadata" in options else {}
        out.append({"class": node.name, "name": item.target.id, "line": item.lineno,
                    "annotation": ann, "default": default, **policy})
    return out


def yaml_top_keys(repo: Repo, rel: str) -> set[str]:
    path = repo.root / rel
    keys: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise GateError(f"missing shipped YAML {rel}") from None
    for raw in text.splitlines():
        if raw and not raw[0].isspace() and not raw.startswith("#") and ":" in raw:
            keys.add(raw.split(":", 1)[0].strip().strip("'\""))
    return keys


class ScopeVisitor(ast.NodeVisitor):
    """Walk a module keeping a qualname stack."""

    def __init__(self):
        self.stack: list[str] = []
        self.class_stack: list[ast.ClassDef] = []
        self._visitors: dict[type[ast.AST], Callable[[ScopeVisitor, ast.AST], None]] = {}

    def visit(self, node):
        node_type = type(node)
        visitor = self._visitors.get(node_type)
        if visitor is None:
            visitor = getattr(type(self), f"visit_{node_type.__name__}", type(self).generic_visit)
            self._visitors[node_type] = visitor
        visitor(self, node)

    @property
    def scope(self) -> str:
        return ".".join(self.stack) or "<module>"

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.class_stack.append(node)
        self.generic_visit(node)
        self.class_stack.pop()
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.on_function(node)
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def on_function(self, node):
        pass


def key_reads(node: ast.AST, keys: set[str]) -> list[tuple[str, int, str]]:
    """Return (key, line, kind) for attribute / getattr / .get / subscript reads of any key in `keys`."""
    found = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Load) and sub.attr in keys:
            found.append((sub.attr, sub.lineno, "attr:" + ast.unparse(sub.value)))
        elif isinstance(sub, ast.Call):
            func = sub.func
            fname = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if fname in {"getattr", "get", "pop", "setdefault"}:
                idx = 1 if fname == "getattr" else 0
                if len(sub.args) > idx and isinstance(sub.args[idx], ast.Constant) and sub.args[idx].value in keys:
                    found.append((sub.args[idx].value, sub.lineno, fname))
        elif isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant) and sub.slice.value in keys:
            if isinstance(sub.ctx, ast.Load):
                found.append((sub.slice.value, sub.lineno, "subscript"))
    return found


def _published_keys(module: str, name: str) -> list[str]:
    value = getattr(import_module(f"agent_py_agent.agent.settings.{module}"), name)
    if not isinstance(value, (set, frozenset)) or not all(isinstance(key, str) for key in value):
        raise TypeError(f"{name} must be a set of string keys")
    return sorted(value)


def _cli_deployment_projection() -> dict[str, list[str]]:
    published = _published_keys("parameter_changes", CLI_WRITABLE_KEYS)
    config = import_module("agent_py_agent.agent.settings.config").AgentConfig
    declared = sorted(item.name for item in fields(config) if item.metadata.get("cli_deployment_write") is True)
    return {"published": published, "declared": declared}


def _registry_effects(keys: list[str]) -> dict[str, str]:
    registry = import_module("agent_py_agent.agent.settings.parameter_registry").parameter_registry()
    if not isinstance(registry, Mapping):
        raise TypeError("parameter_registry() must return a mapping")
    effects = {key: registry[key].effect for key in keys if key in registry}
    for key, effect in effects.items():
        if not isinstance(effect, str):
            raise TypeError(f"parameter_registry()[{key!r}].effect must be a string")
    return effects


def _check_live_reload(key: str) -> None:
    live = import_module("agent_py_agent.agent.settings.live_switches")
    config_module = import_module("agent_py_agent.agent.settings.config")
    path = Path.home() / "boolean-switch-probe.yaml"
    path.write_text(f"{key}: false\n", encoding="utf-8")
    config = config_module.load_config(path)
    if getattr(config, key) is not False:
        raise ValueError(f"loading {key}: false did not produce False")
    live.register_live_config(config)
    for expected in (True, False):
        path.write_text(f"{key}: {str(expected).lower()}\n", encoding="utf-8")
        changed = live.refresh_live_switches(config, force=True)
        if getattr(config, key) is not expected or key not in changed:
            raise ValueError(f"refresh did not apply and report {key}={expected}")


def _check_settings_reload(writer: str, keys: list[str]) -> None:
    changes = import_module("agent_py_agent.agent.settings.parameter_changes")
    registry = import_module("agent_py_agent.agent.settings.parameter_registry").parameter_registry()
    config_module = import_module("agent_py_agent.agent.settings.config")
    live = import_module("agent_py_agent.agent.settings.live_switches")
    key = next((name for name in keys if name in registry and registry[name].writable), None)
    if key is None:
        raise ValueError("no writable immediate AgentConfig boolean to exercise the public settings writer")

    # 每个入口使用独立配置和台账，前一个入口失效也不能让后一个入口误判通过。
    directory = Path.home() / writer
    directory.mkdir()
    path = directory / "settings.yaml"
    path.write_text("", encoding="utf-8")
    default = getattr(config_module.load_config(path), key)
    if type(default) is not bool:
        raise ValueError(f"{key} did not load with a boolean default")
    override = not default
    paths = changes.WritePaths(user_path=path)
    origin = changes.ChangeOrigin(actor="test")
    expected = default
    args = (key,)
    if writer == "set_parameter":
        args = (key, override)
        expected = override
    elif writer == "reset_parameter":
        path.write_text(f"{key}: {str(override).lower()}\n", encoding="utf-8")
    else:
        setup = changes.set_parameter(key, override, paths=paths, origin=origin)
        if not setup.get("ok") or not setup.get("change_id"):
            raise ValueError(f"could not create a change to revert for {key}: {setup.get('code', 'missing change_id')}")
        args = (setup["change_id"],)

    config = config_module.load_config(path)
    initial = not expected
    if getattr(config, key) is not initial:
        raise ValueError(f"probe could not establish the initial value {key}={initial}")
    live.register_live_config(config)
    report = getattr(changes, writer)(*args, paths=paths, origin=origin)
    if not report.get("ok"):
        raise ValueError(f"{writer} did not commit {key}: {report.get('code', 'missing error code')}")
    refresh = report.get("live_refresh", {})
    if refresh.get("status") == "unverified":
        raise ValueError(f"{writer} committed {key} but {HOOK_NAME} failed: {refresh.get('cause')}")
    applied = getattr(config, key)
    if getattr(config_module.load_config(path), key) is not expected:
        raise ValueError(f"{writer} did not persist {key}={expected}")
    if applied is not expected:
        raise ValueError(f"{writer} committed {key}={expected} but the registered config still has {applied!r}; "
                         f"check that {HOOK_NAME} refreshes the committed path before returning")


def _observe_runtime(keys: list[str], refresh_key: str | None, settings_keys: list[str]) -> dict:
    """只在冷进程里读取公开投影，并用临时配置验证直接刷新及设置写入口。"""
    observations = {
        "LIVE_SWITCH_KEYS": lambda: _published_keys("live_switches", "LIVE_SWITCH_KEYS"),
        "DEPLOY_LIVE_SWITCH_KEYS": lambda: _published_keys("live_switches", "DEPLOY_LIVE_SWITCH_KEYS"),
        CLI_WRITABLE_KEYS: _cli_deployment_projection,
        "parameter_registry": lambda: _registry_effects(keys),
    }
    if refresh_key is not None:
        observations[HOOK_NAME] = lambda: _check_live_reload(refresh_key)
    for writer in SETTINGS_WRITERS:
        observations[writer] = lambda writer=writer: _check_settings_reload(writer, settings_keys)
    report = {}
    for name, observe in observations.items():
        try:
            report[name] = {"value": observe()}
        except Exception as error:
            report[name] = {"error": f"{type(error).__name__}: {error}"[:600]}
    return report


_RUNTIME_PROBE = """
import json, os, runpy, sys
from contextlib import redirect_stdout
observe = runpy.run_path(sys.argv[1])["_observe_runtime"]
sys.path.append(os.getcwd())
with redirect_stdout(sys.stderr):
    result = observe(*json.loads(sys.argv[2]))
print(json.dumps(result))
"""


def _runtime_observations(root: Path, keys: set[str], refresh_key: str | None, settings_keys: set[str]) -> dict:
    with tempfile.TemporaryDirectory(prefix="boolean-switch-gate-") as home:
        env = dict.fromkeys((
            "HOME", "MY_AGENT_HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
            "TMPDIR", "TEMP", "TMP",
        ), home)
        if "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        args = json.dumps([sorted(keys), refresh_key, sorted(settings_keys)])
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-c", _RUNTIME_PROBE, str(Path(__file__).resolve()), args],
                cwd=root, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=True,
            )
            return json.loads(result.stdout)
        except subprocess.CalledProcessError as error:
            raise GateError(f"runtime check exited {error.returncode}: {error.stderr.strip()[-600:]}") from error
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            raise GateError(f"runtime check failed: {type(error).__name__}: {error}") from error


def run_gate(root: Path) -> tuple[list[Violation], dict]:
    repo = Repo(root)
    v: list[Violation] = []
    add = lambda *a: v.append(Violation(*a))  # noqa: E731

    # ---- inventory of config bools ---------------------------------------------------------------
    cfg_fields: dict[str, dict] = {}
    for rel, classes in CONFIG_CLASSES.items():
        tree = repo.tree(rel)
        if tree is None:
            raise GateError(f"cannot parse config field declarations in {rel}")
        for f in class_bool_fields(tree, classes):
            f = {**f, "file": rel, "family": FAMILY[rel]}
            cfg_fields.setdefault(f["name"], f)
    if not cfg_fields:
        raise GateError("found no config bool fields; wrong --root?")
    state_b_present = {k for k in cfg_fields if k in STATE_B_CONFIG_KEYS or (
        (fast_named(k) or slow_named(k)) and k not in SEMANTIC_NAME_EXCEPTIONS)}
    state_a = {k for k in cfg_fields if k not in state_b_present}

    live_declared = repo.exists(LIVE_MODULE)
    live_keys = {key for key, row in cfg_fields.items() if row.get("live")}
    deploy_tier = {
        key for key, row in cfg_fields.items() if key in state_a and
        (row["family"] == "agent" and row.get("deployment")
         or row["family"] == "capability" and row.get("host_capability")
         or row["family"] == "runtime_guard")
    }
    deploy_live = live_keys & deploy_tier
    tunable = {key for key, row in cfg_fields.items() if row.get("tunable")}
    usb = {key for key, row in cfg_fields.items() if row.get("settings_write")}
    cli_writable = {key for key, row in cfg_fields.items() if row.get("cli_deployment_write")}
    restart_only = set()
    live_or_session_writable = live_keys | deploy_live | tunable | usb
    for k in sorted(state_a):
        f = cfg_fields[k]
        if f.get("effect") != "restart_gateway":
            continue
        if f["family"] == "agent" and k in deploy_tier and k not in live_or_session_writable:
            restart_only.add(k)
        else:
            add("A-RESTART-SCOPE", f["file"], f["class"], k,
                "restart-bound boolean must be deployment-only and absent from live switches and session writers")

    # ---- State B: config switches ------------------------------------------------------------------
    for k in sorted(state_b_present):
        f = cfg_fields[k]
        add("B-CFG", f["file"], f["class"], k, "State-B config switch: " + STATE_B_CONFIG_KEYS.get(k, "fast-path vocabulary"))
    param_fields = class_bool_fields(repo.tree("agent_py_agent/agent/tooling/registry.py"), ("ToolRegistryParams",))
    for f in param_fields:
        if f["name"] in STATE_B_CONFIG_KEYS:
            add("B-CFG", "agent_py_agent/agent/tooling/registry.py", f["class"], f["name"],
                "State-B params switch: " + STATE_B_CONFIG_KEYS[f["name"]])
    shipped_keys = {family: yaml_top_keys(repo, rel) for family, rel in YAML_FILES.items()}
    for family, keys in shipped_keys.items():
        for k in sorted(keys & STATE_B_CONFIG_KEYS.keys()):
            add("B-YAML", YAML_FILES[family], "<yaml>", k, "State-B key shipped in YAML")
    for k in sorted(live_keys):
        field = cfg_fields[k]
        if field["family"] == "capability" and not field.get("read_on_use"):
            continue
        effects = {"immediate", "auth_pipeline"} if field["family"] == "agent" else {"immediate"}
        if field.get("effect") not in effects:
            add("A-REGISTRY-EFFECT", field["file"], field["class"], k,
                "live field must declare its actual immediate or conditional effect")

    immediate = {k for k in live_keys & state_a if cfg_fields[k]["family"] == "agent"
                 and cfg_fields[k].get("effect") == "immediate"}
    refresh_key = min(immediate, default=None)
    runtime = _runtime_observations(root, state_a, refresh_key, immediate - deploy_tier)
    for name, rule, rel in (
        ("LIVE_SWITCH_KEYS", "A-LIVE-SET", LIVE_MODULE),
        ("DEPLOY_LIVE_SWITCH_KEYS", "A-DEPLOY-SET", LIVE_MODULE),
        (CLI_WRITABLE_KEYS, "A-DEPLOY-CLI", CHANGES),
        ("parameter_registry", "A-REGISTRY-EFFECT", REGISTRY),
        (HOOK_NAME, "A-HOOK", LIVE_MODULE),
    ):
        if "error" in runtime.get(name, {}):
            add(rule, rel, name, refresh_key if name == HOOK_NAME else name, runtime[name]["error"])
    for writer in SETTINGS_WRITERS:
        if "error" in runtime[writer]:
            add("A-HOOK", CHANGES, writer, HOOK_NAME, runtime[writer]["error"])

    actual_live = runtime["LIVE_SWITCH_KEYS"].get("value")
    if actual_live is not None:
        for k in sorted(live_keys - set(actual_live)):
            add("A-LIVE-SET", LIVE_MODULE, "LIVE_SWITCH_KEYS", k, "field marked live is missing from LIVE_SWITCH_KEYS")
        for k in sorted(set(actual_live) - live_keys):
            add("A-LIVE-STALE", LIVE_MODULE, "LIVE_SWITCH_KEYS", k, "published live key has no live boolean field declaration")
    actual_deploy = runtime["DEPLOY_LIVE_SWITCH_KEYS"].get("value")
    if actual_deploy is not None:
        for k in sorted(deploy_live - set(actual_deploy)):
            add("A-DEPLOY-SET", LIVE_MODULE, "DEPLOY_LIVE_SWITCH_KEYS", k, "deployment live key is missing from the published set")
        for k in sorted(set(actual_deploy) - deploy_live):
            add("A-DEPLOY-SET", LIVE_MODULE, "DEPLOY_LIVE_SWITCH_KEYS", k, "published deployment live key has no deployment live field declaration")
    cli_projection = runtime[CLI_WRITABLE_KEYS].get("value")
    if cli_projection is not None:
        declared, published = set(cli_projection["declared"]), set(cli_projection["published"])
        for k in sorted(declared - published):
            add("A-DEPLOY-CLI", CHANGES, CLI_WRITABLE_KEYS, k, "field marked cli_deployment_write is missing from the public export")
        for k in sorted(published - declared):
            add("A-DEPLOY-CLI", CHANGES, CLI_WRITABLE_KEYS, k, "public export includes a key without a cli_deployment_write field declaration")
    actual_effects = runtime["parameter_registry"].get("value")
    if actual_effects is not None:
        for k in sorted(state_a):
            field = cfg_fields[k]
            if k not in actual_effects:
                add("A-UNREGISTERED", field["file"], field["class"], k, "boolean is missing from parameter_registry()")
                continue
            expected = field.get("effect", "restart_gateway")
            if actual_effects[k] != expected:
                add("A-REGISTRY-EFFECT", REGISTRY, "parameter_registry", k,
                    f"registered effect is {actual_effects[k]!r}; field policy requires {expected!r}")

    for rel, func in HOOKS:
        if not _hook_present(repo, rel, func):
            add("A-HOOK", rel, func or "<module>", HOOK_NAME, f"{HOOK_NAME}() not called here")

    scan_live = live_keys | set(actual_live or ()) if live_declared else set(state_a)
    for rel in repo.production_files():
        tree = repo.tree(rel, keep=False)
        if tree is None:
            continue
        _scan_production(rel, tree, scan_live, add)
        _scan_modconsts(rel, tree, add)

    # ---- State A: classification / registry / yaml / deploy writers --------------------------------
    for k in sorted(state_a):
        f = cfg_fields[k]
        if k not in live_keys and k not in restart_only:
            add("A-UNCLASSIFIED", f["file"], f["class"], k, "State-A bool not declared in LIVE_SWITCH_KEYS")
        if f.get("host_only"):
            add("A-UNREGISTERED", f["file"], f["class"], k, "host_only bool is invisible to parameter_registry")
        if f["family"] in shipped_keys and k not in shipped_keys[f["family"]]:
            add("A-YAML", YAML_FILES[f["family"]], "<yaml>", k, "State-A bool missing from shipped YAML")
    for k in sorted(live_keys & state_b_present):
        add("A-LIVE-STALE", LIVE_MODULE, "LIVE_SWITCH_KEYS", k, "State-B switch declared live")
    for k in sorted(deploy_tier - deploy_live - restart_only):
        add("A-DEPLOY-SET", cfg_fields[k]["file"], cfg_fields[k]["class"], k, "deployment-tier bool not in DEPLOY_LIVE_SWITCH_KEYS")
    for k in sorted(deploy_live & (tunable | usb)):
        add("A-DEPLOY-WRITER", UCC, "TUNABLE_KEYS|USER_SETTINGS_BOUNDARY_KEYS", k, "deploy-live bool writable by /settings or the model")
    for k in sorted(k for k in deploy_tier - restart_only if cfg_fields[k]["family"] == "agent" and k not in cli_writable):
        add("A-DEPLOY-CLI", CHANGES, CLI_WRITABLE_KEYS, k, "agent deploy-live bool not writable by `my-agent config set`")

    facts = {
        "config_bools": len(cfg_fields), "state_b_present": sorted(state_b_present), "state_a": len(state_a),
        "live_module": live_declared, "live_keys": None if actual_live is None else len(actual_live),
        "deploy_live_keys": None if actual_deploy is None else len(actual_deploy),
        "deploy_tier": sorted(deploy_tier),
    }
    uniq: dict[str, Violation] = {}
    for item in v:
        uniq.setdefault(item.id, item)
    return sorted(uniq.values(), key=lambda x: (x.rule, x.file, x.scope, x.name)), facts


def _scan_production(rel: str, tree: ast.Module, live: set[str], add) -> None:
    class V(ScopeVisitor):
        def __init__(self):
            super().__init__()
            self.param_stack: list[set[str]] = []
            self.first_state_b_lines: dict[str, int] = {}

        def mention(self, name: str | None, line: int) -> None:
            if rel not in CONFIG_CLASSES and name in STATE_B_CONFIG_KEYS:
                self.first_state_b_lines[name] = min(line, self.first_state_b_lines.get(name, line))

        def visit_Constant(self, node):
            if isinstance(node.value, str):
                self.mention(node.value, node.lineno)

        def visit_Attribute(self, node):
            self.mention(node.attr, node.lineno)
            self.generic_visit(node)

        def visit_keyword(self, node):
            self.mention(node.arg, getattr(node, "lineno", 0) or 0)
            self.generic_visit(node)

        def visit_ClassDef(self, node):
            if PARAM_CLASS_RE.search(node.name) and node.name not in CONFIG_CLASSES.get(rel, ()):
                for field in _bool_fields(node):
                    name, default = field["name"], field["default"]
                    if name in SEMANTIC_NAME_EXCEPTIONS or name in STATE_B_CONFIG_KEYS:
                        continue
                    if (fast_named(name) and default is False) or (slow_named(name) and default is True):
                        if (rel, node.name, name) not in SEMANTIC_PARAM_ALLOWLIST:
                            add("B-FIELD", rel, node.name, name, f"field defaults to the slow path ({default})")
            super().visit_ClassDef(node)

        def visit_FunctionDef(self, node):
            a = node.args
            self.param_stack.append({x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]})
            super().visit_FunctionDef(node)
            self.param_stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def on_function(self, node):
            qual = ".".join([*self.stack, node.name])
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            pairs = list(zip(positional[len(positional) - len(args.defaults):], args.defaults))
            pairs += [(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None]
            for arg, default in pairs:
                if not (isinstance(default, ast.Constant) and isinstance(default.value, bool)):
                    continue
                name = arg.arg
                if name in SEMANTIC_NAME_EXCEPTIONS or (rel, qual, name) in SEMANTIC_PARAM_ALLOWLIST:
                    continue
                if (fast_named(name) and default.value is False) or (slow_named(name) and default.value is True):
                    add("B-PARAM", rel, qual, name, f"parameter defaults to the slow path ({default.value}) at line {node.lineno}")

            self.scan_constructor(node, qual)

        def scan_constructor(self, node, qual):
            is_ctor = node.name in {"__init__", "__post_init__"} or (rel, node.name) in CONSTRUCTION_FUNCS
            if rel == LIVE_MODULE or not is_ctor:
                return
            own_fields = set()
            if self.class_stack:
                cls = self.class_stack[-1]
                own_fields = {i.target.id for i in cls.body if isinstance(i, ast.AnnAssign) and isinstance(i.target, ast.Name)}
                if rel in CONFIG_CLASSES and cls.name in CONFIG_CLASSES[rel]:
                    return
            for key, line, kind in key_reads(node, live):
                if kind == "attr:self" and key in own_fields:
                    continue
                if (rel, qual, key) in SNAP_ALLOWLIST:
                    continue
                add("A-SNAP", rel, qual, key, f"live switch read at construction time ({kind}, line {line})")
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in SNAP_HELPERS:
                    if (rel, qual, sub.func.id) not in SNAP_ALLOWLIST:
                        add("A-SNAP", rel, qual, sub.func.id, f"switch helper evaluated at construction time (line {sub.lineno})")

        def visit_Call(self, node):
            for kw in node.keywords:
                if kw.arg not in PURE_FAST_PARAMS or (isinstance(kw.value, ast.Constant) and kw.value.value is True):
                    continue
                passthrough = (isinstance(kw.value, ast.Name) and kw.value.id == kw.arg
                               and bool(self.param_stack) and kw.arg in self.param_stack[-1])
                literal_false = isinstance(kw.value, ast.Constant) and kw.value.value is False
                # scan_budget also names budget objects in some callees: only the literal slow value counts there.
                if passthrough or (kw.arg == "scan_budget" and not literal_false):
                    continue
                if (rel, self.scope, kw.arg) not in SEMANTIC_PARAM_ALLOWLIST:
                    add("B-CALL", rel, self.scope, kw.arg,
                        f"passes {ast.unparse(kw.value)[:60]} to a pure fast-path parameter (line {node.lineno})")
            self.generic_visit(node)

        def visit_Compare(self, node):
            # 'scan_budget' in inspect.signature(fn).parameters  -> slow fallback branch for older signatures
            if (isinstance(node.left, ast.Constant) and node.left.value in PURE_FAST_PARAMS
                    and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
                    and "signature" in ast.unparse(node.comparators[0])):
                add("B-PROBE", rel, self.scope, node.left.value, f"signature probe keeps a slow fallback (line {node.lineno})")
            self.generic_visit(node)

    visitor = V()
    visitor.visit(tree)
    for key, line in visitor.first_state_b_lines.items():
        add("B-READ", rel, "<file>", key, f"production code still names State-B switch (first at line {line})")


def _scan_modconsts(rel: str, tree: ast.Module, add) -> None:
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if not (isinstance(value, ast.Constant) and isinstance(value.value, bool)):
                continue
            for t in targets:
                if isinstance(t, ast.Name) and t.id.isupper() and (MODCONST_RE.search(t.id) or fast_named(t.id.lower())):
                    if (rel, t.id) not in MODCONST_ALLOWLIST:
                        add("B-MODCONST", rel, "<module>", t.id, f"module-level bool switch constant = {value.value} (line {node.lineno})")


def _hook_present(repo: Repo, rel: str, func: str | None) -> bool:
    tree = repo.tree(rel)
    if tree is None:
        return False
    scopes: list[ast.AST] = [tree]
    if func is not None:
        scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func]
    local_functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    seen: set[ast.AST] = set()
    while scopes:
        scope = scopes.pop()
        if scope in seen:
            continue
        seen.add(scope)
        for sub in ast.walk(scope):
            if isinstance(sub, ast.Call):
                f = sub.func
                name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
                if name == HOOK_NAME:
                    return True
                if isinstance(f, ast.Name) and name in local_functions:
                    scopes.append(local_functions[name])
    return False


# ---- baseline ---------------------------------------------------------------------------------------
def load_baseline(path: Path) -> tuple[list[str], int] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != BASELINE_SCHEMA or not isinstance(data.get("entries"), list):
        raise GateError(f"{path}: not a {BASELINE_SCHEMA} file")
    entries = [str(e) for e in data["entries"]]
    bad = [e for e in entries if not ID_RE.match(e)]
    if bad:
        raise GateError(f"{path}: malformed entries {bad[:3]}")
    return entries, int(data.get("frozen_count", len(entries)))


def write_baseline(path: Path, entries: list[str], anchor: str) -> None:
    payload = {
        "schema": BASELINE_SCHEMA,
        "rule": "shrink-only: entries may only be removed (--prune-baseline); frozen_count never grows",
        "anchor": anchor,
        "frozen_count": len(entries),
        "entries": sorted(entries),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--root", default=None, help="repository root (default: parent of scripts/)")
    ap.add_argument("--baseline", default=None, help=f"baseline JSON (default: <root>/{BASELINE_REL})")
    ap.add_argument("--strict", action="store_true", help="ignore the baseline")
    ap.add_argument("--json", action="store_true", help="print a JSON report")
    ap.add_argument("--write-baseline", action="store_true", help="create the baseline (refuses to overwrite)")
    ap.add_argument("--prune-baseline", action="store_true", help="remove fixed entries, lower frozen_count")
    ap.add_argument("--anchor", default="", help="anchor commit recorded by --write-baseline")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parent.parent
    baseline_path = Path(args.baseline) if args.baseline else root / BASELINE_REL
    try:
        violations, facts = run_gate(root)
        ids = [x.id for x in violations]
        if args.write_baseline:
            if baseline_path.exists():
                print(f"refusing to overwrite {baseline_path}: the baseline is shrink-only (use --prune-baseline)")
                return 1
            write_baseline(baseline_path, ids, args.anchor)
            print(f"wrote {len(ids)} entries to {baseline_path}")
            return 0
        loaded = None if args.strict else load_baseline(baseline_path)
    except GateError as exc:
        print(f"boolean-switch gate error: {exc}", file=sys.stderr)
        return 2
    baseline, frozen = (loaded if loaded is not None else ([], 0))
    base_set = set(baseline)
    new = [x for x in violations if x.id not in base_set]
    fixed = sorted(base_set - set(ids))
    growth = len(baseline) > frozen
    if args.prune_baseline and loaded is not None:
        keep = [e for e in baseline if e in set(ids)]
        write_baseline(baseline_path, keep, json.loads(baseline_path.read_text(encoding="utf-8")).get("anchor", ""))
        print(f"pruned {len(baseline) - len(keep)} fixed entries; {len(keep)} remain")
        baseline, base_set, fixed = keep, set(keep), []
        new = [x for x in violations if x.id not in base_set]
    if args.json:
        print(json.dumps({
            "ok": not new and not growth, "facts": facts, "violations": [x.__dict__ | {"id": x.id} for x in violations],
            "new": [x.id for x in new], "baselined": len(violations) - len(new), "fixed_baseline_entries": fixed,
            "baseline_growth": growth,
        }, ensure_ascii=False, indent=1))
    else:
        for x in new:
            print(f"{x.rule} {x.file} [{x.scope}] {x.name} — {x.message}")
        if fixed:
            print(f"note: {len(fixed)} baseline entries are fixed; run --prune-baseline in the merge commit")
        if growth:
            print(f"baseline grew past frozen_count={frozen}: the baseline is shrink-only")
        print(f"boolean-switch gate: {len(new)} new, {len(violations) - len(new)} baselined, {len(fixed)} fixed-in-baseline"
              f" (config bools={facts['config_bools']}, live declared={facts['live_module']})")
    return 1 if new or growth else 0


if __name__ == "__main__":
    sys.exit(main())
