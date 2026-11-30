"""校验两个 Python 3.14 ABI 共用的打包合同。"""
from __future__ import annotations

from pathlib import Path

import tomllib
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

_PROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"


def test_package_requires_at_least_python_314():
    project = tomllib.loads(_PROJECT.read_text(encoding="utf-8"))["project"]
    python_floor = SpecifierSet(project["requires-python"])
    assert "3.13.99" not in python_floor
    assert "3.14.0" in python_floor
    assert "3.15.0" in python_floor


def test_scale_extra_declares_one_pure_python_psycopg_without_abi_markers():
    project = tomllib.loads(_PROJECT.read_text(encoding="utf-8"))["project"]
    drivers = [Requirement(value) for value in project["optional-dependencies"]["scale"]]
    assert [item for item in drivers if item.name == "psycopg"] == [Requirement("psycopg>=3.1")]
