# LLM: 合成仓库覆盖布尔开关规则和缩减基线，真实源码覆盖公开投影与热刷新。运行探针使用临时 HOME。
"""Self-tests for scripts/check_boolean_switches_and_hot_reload.py."""
from __future__ import annotations

import importlib.util
import json
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE_PATH = ROOT / "scripts" / "check_boolean_switches_and_hot_reload.py"
CHANGES_PATH = "agent_py_agent/agent/settings/parameter_changes.py"


def _gate():
    cached = sys.modules.get("bool_switch_gate")
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location("bool_switch_gate", GATE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve the defining module through sys.modules
    spec.loader.exec_module(module)
    return module


_FILES = {
    "agent_py_agent/agent/settings/config.py": """
        import json
        from dataclasses import dataclass, field

        def load_config(path):
            values = {}
            for row in path.read_text(encoding="utf-8").splitlines():
                key, value = row.split(":", 1)
                values[key] = json.loads(value)
            config = AgentConfig(**values)
            config.config_path = path
            return config

        @dataclass
        class AgentConfig:
            stream_enabled: bool = field(default=True, metadata={"live": True, "effect": "immediate"})
            audit_enabled: bool = field(default=True, metadata={
                "live": True, "effect": "immediate", "deployment": True, "cli_deployment_write": True,
            })
            delivery_label: str = field(default="", metadata={"cli_deployment_write": True})
    """,
    "agent_py_agent/agent/settings/capability_config.py": """
        from dataclasses import dataclass, field
        @dataclass
        class CapabilityConfig:
            tool_program_enabled: bool = field(default=True, metadata={"live": True})
    """,
    "agent_py_agent/agent/settings/deployment_policy.py": """
        from dataclasses import dataclass, field
        @dataclass
        class RuntimeGuardPolicy:
            terminal_block_enabled: bool = field(default=False, metadata={"live": True, "effect": "immediate"})
    """,
    "agent_py_agent/config/agent_config.yaml": "stream_enabled: true\naudit_enabled: true\n",
    "agent_py_agent/config/capability_config.yaml": "tool_program_enabled: true\n",
    CHANGES_PATH: """
        from dataclasses import dataclass, fields
        from .config import AgentConfig
        from .live_switches import registered_configs, refresh_live_switches

        CLI_DEPLOYMENT_WRITABLE_KEYS = frozenset(
            item.name for item in fields(AgentConfig) if item.metadata.get("cli_deployment_write")
        )
        history = {}

        @dataclass
        class WritePaths:
            user_path: object

        @dataclass
        class ChangeOrigin:
            actor: str

        def _commit(path, contents):
            history[path] = path.read_text(encoding="utf-8")
            path.write_text(contents, encoding="utf-8")
            return {"ok": True, "change_id": "probe-change"}

        def _refresh(report, path):
            if path in registered_configs:
                try:
                    refresh_live_switches(registered_configs[path])
                except TypeError as error:
                    report["live_refresh"] = {"status": "unverified", "cause": type(error).__name__}
            return report

        def set_parameter(key, value, *, paths, origin):
            report = _commit(paths.user_path, f"{key}: {str(value).lower()}\\n")
            return _refresh(report, paths.user_path)

        def reset_parameter(key, *, paths, origin):
            report = _commit(paths.user_path, "")
            return _refresh(report, paths.user_path)

        def revert_change(change_id, *, paths, origin):
            if change_id != "probe-change" or paths.user_path not in history:
                return {"ok": False, "code": "CHANGE_NOT_FOUND"}
            report = _commit(paths.user_path, history[paths.user_path])
            return _refresh(report, paths.user_path)
    """,
    "agent_py_agent/agent/agent_core/runtime_mixin.py": """
        def _run_once_with_params(agent):
            refresh_live_switches(agent.config)
    """,
    "agent_py_agent/agent/auth/manager.py": "def authenticate(cfg):\n    refresh_live_switches(cfg)\n",
    "agent_py_agent/cli/daemon.py": "def tick(cfg):\n    refresh_live_switches(cfg)\n",
    "agent_py_agent/agent/settings/live_switches.py": """
        from .config import load_config

        LIVE_SWITCH_KEYS = frozenset({"stream_enabled", "audit_enabled", "tool_program_enabled", "terminal_block_enabled"})
        DEPLOY_LIVE_SWITCH_KEYS = frozenset({"audit_enabled", "terminal_block_enabled"})
        registered_configs = {}

        def register_live_config(config):
            config.registered = True
            registered_configs[config.config_path] = config

        def refresh_live_switches(config, *, force=False):
            assert config.registered
            fresh = load_config(config.config_path)
            changed = set()
            for key in LIVE_SWITCH_KEYS:
                if hasattr(fresh, key) and getattr(fresh, key) != getattr(config, key):
                    setattr(config, key, getattr(fresh, key))
                    changed.add(key)
            return frozenset(changed)
    """,
    "agent_py_agent/agent/settings/parameter_registry.py": """
        from dataclasses import fields
        from types import SimpleNamespace
        from .capability_config import CapabilityConfig
        from .config import AgentConfig
        from .deployment_policy import RuntimeGuardPolicy

        def parameter_registry():
            return {
                item.name: SimpleNamespace(
                    effect=item.metadata.get("effect", "restart_gateway"),
                    writable=group is AgentConfig and not item.metadata.get("deployment"),
                )
                for group in (AgentConfig, CapabilityConfig, RuntimeGuardPolicy)
                for item in fields(group)
            }
    """,
    "agent_py_agent/agent/service.py": """
        class Service:
            def __init__(self, config):
                self.config = config
            def stream(self):
                return self.config.stream_enabled
    """,
}


def _repo(tmp_path: Path, **overrides: str) -> Path:
    for rel, text in {**_FILES, **overrides}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return tmp_path


def _rules(root: Path) -> set[tuple[str, str]]:
    violations, _facts = _gate().run_gate(root)
    return {(item.rule, item.name) for item in violations}


def test_clean_synthetic_repo_has_no_violations(tmp_path):
    assert _rules(_repo(tmp_path)) == set()


def test_cli_deployment_projection_must_be_exported(tmp_path):
    changes = _FILES[CHANGES_PATH].replace("CLI_DEPLOYMENT_WRITABLE_KEYS =", "UNEXPORTED_KEYS =", 1)
    assert _rules(_repo(tmp_path, **{CHANGES_PATH: changes})) == {("A-DEPLOY-CLI", "CLI_DEPLOYMENT_WRITABLE_KEYS")}


def test_cli_deployment_projection_must_match_all_marked_fields(tmp_path):
    changes = textwrap.dedent(_FILES[CHANGES_PATH])
    changes += '\nCLI_DEPLOYMENT_WRITABLE_KEYS = frozenset({"audit_enabled", "stream_enabled"})\n'
    assert _rules(_repo(tmp_path, **{CHANGES_PATH: changes})) == {
        ("A-DEPLOY-CLI", "delivery_label"), ("A-DEPLOY-CLI", "stream_enabled"),
    }


def test_settings_writers_report_bad_refresh_call_even_when_write_commits(tmp_path):
    changes = _FILES[CHANGES_PATH].replace("refresh_live_switches(registered_configs[path])", "refresh_live_switches()")
    root = _repo(tmp_path, **{CHANGES_PATH: changes})
    violations, _ = _gate().run_gate(root)
    assert {item.scope for item in violations} == {"set_parameter", "reset_parameter", "revert_change"}
    assert all(item.rule == "A-HOOK" and "committed" in item.message and "TypeError" in item.message for item in violations)


@pytest.mark.parametrize("writer", ("set_parameter", "reset_parameter", "revert_change"))
def test_settings_writer_must_refresh_before_returning(tmp_path, writer):
    before, entry = _FILES[CHANGES_PATH].split(f"def {writer}(", 1)
    changes = before + f"def {writer}(" + entry.replace("return _refresh(report, paths.user_path)", "return report", 1)
    root = _repo(tmp_path, **{CHANGES_PATH: changes})
    violations, _ = _gate().run_gate(root)
    assert [(item.rule, item.scope) for item in violations] == [("A-HOOK", writer)]
    assert "registered config still has" in violations[0].message


@pytest.mark.parametrize(("rel", "old", "new", "expected"), [
    ("live_switches.py", '"stream_enabled", ', "", ("A-LIVE-SET", "stream_enabled")),
    ("live_switches.py", '"stream_enabled", ', '"unknown_enabled", "stream_enabled", ', ("A-LIVE-STALE", "unknown_enabled")),
    ("live_switches.py", 'frozenset({"audit_enabled", "terminal_block_enabled"})',
     'frozenset({"stream_enabled", "terminal_block_enabled"})', ("A-DEPLOY-SET", "audit_enabled")),
    ("live_switches.py", 'frozenset({"audit_enabled", "terminal_block_enabled"})',
     'frozenset({"stream_enabled", "terminal_block_enabled"})', ("A-DEPLOY-SET", "stream_enabled")),
    ("live_switches.py", "return frozenset(changed)", "return frozenset()", ("A-HOOK", "audit_enabled")),
    ("live_switches.py", "LIVE_SWITCH_KEYS =", "UNEXPORTED_KEYS =", ("A-LIVE-SET", "LIVE_SWITCH_KEYS")),
    ("live_switches.py", "return frozenset(changed)", "return (", ("A-LIVE-SET", "LIVE_SWITCH_KEYS")),
    ("parameter_registry.py", 'item.metadata.get("effect", "restart_gateway")', '"restart_gateway"',
     ("A-REGISTRY-EFFECT", "stream_enabled")),
    ("parameter_registry.py", "for item in fields(group)", 'for item in fields(group) if item.name != "stream_enabled"',
     ("A-UNREGISTERED", "stream_enabled")),
])
def test_runtime_wiring_violations(tmp_path, rel, old, new, expected):
    path = "agent_py_agent/agent/settings/" + rel
    assert old in _FILES[path]
    assert expected in _rules(_repo(tmp_path, **{path: _FILES[path].replace(old, new, 1)}))


def test_refresh_stub_fails_with_correct_published_sets_and_registry(tmp_path):
    path = "agent_py_agent/agent/settings/live_switches.py"
    exports = textwrap.dedent(_FILES[path]).split("def refresh_live_switches", 1)[0]
    root = _repo(tmp_path, **{path: exports + "def refresh_live_switches(config, *, force=False):\n    return frozenset()\n"})
    assert _rules(root) == {("A-HOOK", "audit_enabled"), ("A-HOOK", "refresh_live_switches")}


@pytest.mark.parametrize(("rel", "expected"), [
    ("live_switches.py", ("A-LIVE-SET", "LIVE_SWITCH_KEYS")),
    ("parameter_registry.py", ("A-REGISTRY-EFFECT", "parameter_registry")),
])
def test_missing_runtime_module_is_a_violation(tmp_path, rel, expected):
    root = _repo(tmp_path)
    (root / "agent_py_agent/agent/settings" / rel).unlink()
    assert expected in _rules(root)


@pytest.mark.parametrize(("rel", "text", "expected"), [
    ("agent_py_agent/agent/settings/config.py",
     "from dataclasses import dataclass\n@dataclass\nclass AgentConfig:\n    stream_enabled: bool = True\n"
     "    audit_enabled: bool = True\n    store_result_cache_enabled: bool = False\n",
     ("B-CFG", "store_result_cache_enabled")),
    ("agent_py_agent/agent/feature.py", "def scan(*, cheap_checks: bool = False):\n    return cheap_checks\n",
     ("B-PARAM", "cheap_checks")),
    ("agent_py_agent/agent/feature.py", "def scan(*, include_archives: bool = True):\n    return include_archives\n",
     ("B-PARAM", "include_archives")),
    ("agent_py_agent/agent/feature.py", "def run(store):\n    return store.list_records(cheap_checks=False)\n",
     ("B-CALL", "cheap_checks")),
    ("agent_py_agent/agent/feature.py", "class ScanOptions:\n    cheap_checks: bool = False\n",
     ("B-FIELD", "cheap_checks")),
    ("agent_py_agent/agent/feature.py", "def scan(fn):\n    return 'cheap_checks' in inspect.signature(fn).parameters\n",
     ("B-PROBE", "cheap_checks")),
    ("agent_py_agent/agent/feature.py", r"KEY = 'decision_connection_reuse_\x65nabled'" + "\n",
     ("B-READ", "decision_connection_reuse_enabled")),
    ("agent_py_agent/agent/feature.py", "LOOKUP_CACHE_ENABLED = True\n", ("B-MODCONST", "LOOKUP_CACHE_ENABLED")),
    ("agent_py_agent/agent/feature.py",
     "class Backend:\n    def __init__(self, config):\n        self.stream = config.stream_enabled\n",
     ("A-SNAP", "stream_enabled")),
    ("agent_py_agent/agent/settings/config.py",
     _FILES["agent_py_agent/agent/settings/config.py"].replace('"deployment": True', '"deployment": True, "settings_write": True'),
     ("A-DEPLOY-WRITER", "audit_enabled")),
    ("agent_py_agent/agent/settings/config.py",
     _FILES["agent_py_agent/agent/settings/config.py"].replace(
         'field(default=True, metadata={"live": True, "effect": "immediate"})', 'True', 1),
     ("A-UNCLASSIFIED", "stream_enabled")),
    ("agent_py_agent/agent/agent_core/runtime_mixin.py", "def _run_once_with_params(agent):\n    return None\n",
     ("A-HOOK", "refresh_live_switches")),
    ("agent_py_agent/agent/settings/config.py",
     _FILES["agent_py_agent/agent/settings/config.py"].replace(', "effect": "immediate"', '', 1),
     ("A-REGISTRY-EFFECT", "stream_enabled")),
])
def test_each_rule_catches_a_new_violation(tmp_path, rel, text, expected):
    assert expected in _rules(_repo(tmp_path, **{rel: text}))


@pytest.mark.parametrize("entry", [
    '"live": build()', '"deployment": "true"', '"effect": select_timing()',
    '"settings_write": 1', '"cli_deployment_write": read_flag()',
])
def test_field_policy_markers_require_literal_values(tmp_path, entry):
    config = "agent_py_agent/agent/settings/config.py"
    root = _repo(tmp_path, **{config: _FILES[config].replace('"live": True, "effect": "immediate"', entry, 1)})
    with pytest.raises(_gate().GateError, match="AgentConfig.stream_enabled"):
        _gate().run_gate(root)


def test_config_source_parse_failure_cannot_skip_its_policy_fields(tmp_path):
    config = "agent_py_agent/agent/settings/config.py"
    root = _repo(tmp_path, **{config: "class AgentConfig(:\n"})
    with pytest.raises(_gate().GateError, match="settings/config.py"):
        _gate().run_gate(root)


@pytest.mark.parametrize(("deployment", "tunable", "cli_writable"), [
    (True, False, False), (False, False, False), (True, True, False), (True, False, True),
])
def test_restart_boolean_is_checked_as_deployment_only(tmp_path, deployment, tunable, cli_writable):
    config = "agent_py_agent/agent/settings/config.py"
    yaml = "agent_py_agent/config/agent_config.yaml"
    metadata = {"effect": "restart_gateway", "deployment": deployment, "cli_deployment_write": cli_writable}
    if tunable:
        metadata["settings_write"] = True
    root = _repo(tmp_path, **{
        config: textwrap.dedent(_FILES[config]) + f"    topology_enabled: bool = field(default=True, metadata={metadata!r})\n",
        yaml: _FILES[yaml] + "topology_enabled: true\n",
    })
    rules = _rules(root)
    if deployment and not tunable:
        assert rules == set()
    else:
        assert ("A-RESTART-SCOPE", "topology_enabled") in rules


def test_baseline_is_shrink_only(tmp_path):
    gate = _gate()
    root = _repo(tmp_path, **{"agent_py_agent/agent/feature.py": "def scan(*, bounded: bool = False):\n    return 1\n"})
    baseline = tmp_path / "baseline.json"
    assert gate.main(["--root", str(root), "--baseline", str(baseline), "--write-baseline"]) == 0
    assert gate.main(["--root", str(root), "--baseline", str(baseline)]) == 0
    assert gate.main(["--root", str(root), "--baseline", str(baseline), "--write-baseline"]) == 1
    data = json.loads(baseline.read_text(encoding="utf-8"))
    data["entries"].append("B-PARAM|agent_py_agent/agent/feature.py|other|bounded")
    baseline.write_text(json.dumps(data), encoding="utf-8")
    assert gate.main(["--root", str(root), "--baseline", str(baseline)]) == 1
    assert gate.main(["--root", str(root), "--baseline", str(baseline), "--strict"]) == 1


def test_repository_has_no_violation_outside_the_baseline():
    assert _gate().main(["--root", str(ROOT), "--strict"]) == 0
