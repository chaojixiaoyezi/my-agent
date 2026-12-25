"""主控 12-18 09:2x 无防御清单 A：轮次件打包发现阶段读不了的原件计入 kept，不再静默跳过。

红（3516caa79）：读不了的包件或事实被跳过，回执 kept 为 0。
绿：同样留在原处，回执 kept 记了它。
"""
from __future__ import annotations

import time

import pytest

# 打包只走盘上的散件（老版本写下的）；和原测试一样让本进程按老写法写散件，不然包件已是库里的行，打包根本不碰。
from agent_py_agent.tests.test_fr_pack_bundles_facts import (
    CHANNELS,
    GRACE,
    _env,
    _legacy_loose_turn_pack_fixture,  # noqa: F401
    _maintain,
    _turn,
)


@pytest.mark.parametrize("channel", CHANNELS)
def test_an_unreadable_bundle_is_kept_and_counted(tmp_path, channel):
    env = _env(tmp_path, channel)
    bundle, _, _ = _turn(env, 0)
    bundle.chmod(0)
    try:
        step = _maintain(env, time.time() + GRACE + 60)
    finally:
        bundle.chmod(0o600)
    assert bundle.exists() and step["kept"] >= 1, step


@pytest.mark.parametrize("channel", CHANNELS)
def test_an_unreadable_fact_is_kept_and_counted(tmp_path, channel):
    env = _env(tmp_path, channel)
    bundle, markdown, facts = _turn(env, 0)
    # 只留事实：包件走查不会经 _bundle_settled 去读它。
    bundle.unlink()
    markdown.unlink()
    fact = facts / "task.json"
    fact.chmod(0)
    try:
        step = _maintain(env, time.time() + GRACE + 60)
    finally:
        fact.chmod(0o600)
    assert fact.exists() and step["kept"] >= 1, step
