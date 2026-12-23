"""任务 002 子代理 3 红测试（提交 4b7a57153 P0）：
回合文件打包发现阶段未隔离 _bundle_settled 关联事实读取与 _sorted_names 目录扫描的 OSError，
导致真实回合（包件与事实并存）中 task.json 不可读或日目录不可列时，run_owner_retention_if_due 整拍崩溃且永不落盘。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import kept_files, owner_maintenance
from agent_py_agent.tests.test_fr_pack_bundles_facts import CHANNELS, GRACE, _env, _turn


@pytest.fixture(autouse=True)
def _legacy_loose_turn_pack_fixture():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("channel", CHANNELS)
def test_unreadable_fact_with_live_bundle_does_not_crash_owner_maintenance(tmp_path, channel):
    env = _env(tmp_path, channel)
    bundle, markdown, facts = _turn(env, 0)
    fact = facts / "task.json"
    fact.chmod(0)
    try:
        owner_maintenance.run_owner_retention_if_due(env.home, now=time.time() + GRACE + 60)
    finally:
        fact.chmod(0o600)
    marker_path = Path(env.home.owner_data_dir) / "maintenance.json"
    assert marker_path.is_file(), "maintenance.json 未落盘，整拍维护因未捕获异常中断"
    marker = json.loads(marker_path.read_text())
    step = marker.get("storage_maintenance", {}).get("turn_file_pack", {})
    assert bundle.exists() and markdown.exists() and fact.exists()
    assert step.get("kept", 0) >= 1 or step.get("reason"), step


@pytest.mark.parametrize("channel", CHANNELS)
def test_unlistable_bundle_day_dir_does_not_crash_owner_maintenance(tmp_path, channel):
    env = _env(tmp_path, channel)
    bundle, _, _ = _turn(env, 0)
    day_dir = bundle.parent
    day_dir.chmod(0)
    try:
        owner_maintenance.run_owner_retention_if_due(env.home, now=time.time() + GRACE + 60)
    finally:
        day_dir.chmod(0o700)
    marker_path = Path(env.home.owner_data_dir) / "maintenance.json"
    assert marker_path.is_file(), "maintenance.json 未落盘，目录不可列导致该户整拍维护崩溃"
