
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_py_agent.agent.core import SimpleAgent

from pathlib import Path

from agent_py_agent.agent.capability.config import CapabilityConfig

from ....agent_core.runner.timeout_policy import runner_timeout_disabled
from ....capability.runtime_config_reload import (
    default_capability_config_path,
    load_capability_config_snapshot,
)
from ....runtime_errors import runtime_error_report


def _dispatch_capability_config(agent: SimpleAgent) -> CapabilityConfig:
    cfg, load_error = _runtime_capability_config(agent)
    agent._capability_config_load_error = load_error
    if _runner_timeouts_disabled(getattr(agent, "config", None)):
        cfg.subagent_run_timeout = 0
    return cfg


def _runtime_capability_config(agent: SimpleAgent) -> tuple[CapabilityConfig, dict[str, object] | None]:
    path = Path(getattr(agent, "capability_config_path", "") or default_capability_config_path(getattr(agent, "root", ".")))
    try:
        snapshot = load_capability_config_snapshot(path)
    except FileNotFoundError:
        return CapabilityConfig(), None
    except (OSError, TypeError, ValueError) as exc:
        return CapabilityConfig(), _capability_config_load_error(path, exc)
    agent.capability_config_path = path
    agent._capability_config_runtime_snapshot = snapshot
    return snapshot.config, None


def _capability_config_load_error(path: Path, exc: BaseException) -> dict[str, object]:
    report = runtime_error_report(exc, context="dispatch.capability_config.load")
    return {"path": str(path), **report}


def _runner_timeouts_disabled(config: object) -> bool:
    return runner_timeout_disabled(config)
