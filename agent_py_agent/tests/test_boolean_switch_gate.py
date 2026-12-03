# LLM: 布尔开关二元律门禁的自测：合成最小仓库验证每条规则会抓到新增违例、基线只减不增，
#   并在真实仓库上确认没有基线外的新违例。纯 AST/文件读取，不导入产品代码、不写 ~/.my-agent。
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
        from dataclasses import dataclass, field
        @dataclass
        class AgentConfig:
            stream_enabled: bool = field(default=True, metadata={"live": True, "effect": "immediate"})
            audit_enabled: bool = field(default=True, metadata={
                "live": True, "effect": "immediate", "deployment": True, "cli_deployment_write": True,
            })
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
    "agent_py_agent/agent/settings/parameter_changes.py": """
        from .live_switches import refresh_live_switches
        def set_parameter():
            refresh_live_switches()
        def reset_parameter():
            refresh_live_switches()
        def revert_change():
            refresh_live_switches()
    """,
    "agent_py_agent/agent/agent_core/runtime_mixin.py": """
        def _run_once_with_params(agent):
            refresh_live_switches(agent.config)
    """,
    "agent_py_agent/agent/auth/manager.py": "def authenticate(cfg):\n    refresh_live_switches(cfg)\n",
    "agent_py_agent/cli/daemon.py": "def tick(cfg):\n    refresh_live_switches(cfg)\n",
    "agent_py_agent/agent/settings/live_switches.py": """
        def refresh_live_switches(config=None):
            return frozenset()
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
    assert _gate().main(["--root", str(ROOT)]) == 0
