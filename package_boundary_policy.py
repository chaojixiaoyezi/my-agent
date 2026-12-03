from __future__ import annotations

"""Authoritative production-distribution boundary for my-agent.

This module is intentionally repository-level: ``setup.py`` uses it while
building the wheel, and boundary checks use the same functions afterwards.
Source checkouts retain developer harnesses for tests, but production wheels
must not contain them.
"""

from pathlib import PurePosixPath

_CONTRACT_PREFIX = "agent_py_agent.agent.contracts."

# 保留仍有源码的开发专用审阅模块，并沿用离线合同的命名规则。
DEV_ONLY_CONTRACT_MODULES = frozenset({"real_run_review"})


def is_dev_only_module(module_name: str) -> bool:
    name = str(module_name or "").strip()
    if not name.startswith(_CONTRACT_PREFIX):
        return False
    base = name.removeprefix(_CONTRACT_PREFIX).split(".", 1)[0]
    return base.startswith("offline_") or base in DEV_ONLY_CONTRACT_MODULES


# LLM: Reject unsafe archive paths before release scanners touch a matching source path; the same
# rule also excludes developer modules during builds. Normal package/runtime paths stay unchanged.
# 函数用途: 统一拒绝越界归档路径和开发专用模块，防止验包时沿恶意文件名读取仓库之外的文件。
def forbidden_distribution_member(member_name: str) -> bool:
    """Return True when an archive member cannot belong to a production wheel."""

    path = PurePosixPath(str(member_name or "").replace("\\", "/"))
    parts = path.parts
    if path.is_absolute() or ".." in parts or (parts and ":" in parts[0]):
        return True
    if len(parts) >= 2 and parts[:2] == ("agent_py_agent", "tests"):
        return True
    if path.suffix != ".py" or not parts or parts[0] != "agent_py_agent":
        return False
    module = ".".join((*parts[:-1], path.stem))
    return is_dev_only_module(module)


__all__ = [
    "DEV_ONLY_CONTRACT_MODULES",
    "forbidden_distribution_member",
    "is_dev_only_module",
]
